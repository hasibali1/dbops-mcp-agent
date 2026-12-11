"""The tools themselves: fixed, purpose-built operations, not arbitrary SQL.

Each tool wraps one backend capability, applies the guardrails, writes an
audit record (including for denied attempts), and returns a JSON-serializable
dict with the evidence and a plain-English assessment. The assessments are
deliberately rule-based and explainable — when a tool says "downsize
candidate", it shows the numbers that produced that conclusion.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .audit import AuditLogger
from .backends import Backend, BackendError, make_backend
from .config import Config
from .guardrails import GuardrailError, check_write_gate, clamp_limit

BACKUP_RPO_TARGET_HOURS = 24.0
IDLE_IN_TRANSACTION_WARN_SECONDS = 900

# Illustrative monthly prices for the demo instance family, used only to
# size the *order of magnitude* of a right-sizing saving. Not a quote;
# real pricing depends on region, term, and licensing.
_ILLUSTRATIVE_MONTHLY_USD = {
    "db.r6g.large": 190,
    "db.r6g.xlarge": 380,
    "db.r6g.2xlarge": 760,
    "db.r6g.4xlarge": 1520,
    "db.r6g.8xlarge": 3040,
}
_SIZE_LADDER = list(_ILLUSTRATIVE_MONTHLY_USD)


class ToolError(Exception):
    """An error the model should see as a tool result, not a crash."""

    def __init__(self, message: str, code: str = "tool_error"):
        super().__init__(message)
        self.code = code


def fingerprint(query_text: str | None) -> str | None:
    """Normalize a query into a fingerprint: literals become placeholders."""
    if not query_text:
        return None
    text = re.sub(r"'(?:[^']|'')*'", "?", query_text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "?", text)
    text = re.sub(r"\(\s*\?(?:\s*,\s*\?)+\)", "(?)", text)
    return re.sub(r"\s+", " ", text).strip()


def _slow_query_hint(row: dict[str, Any]) -> str:
    examined, returned = row.get("rows_examined"), row.get("rows_returned")
    calls, mean_ms = row.get("calls") or 0, row.get("mean_ms") or 0
    if examined and returned and examined / max(returned, 1) > 100:
        return ("examines >100x the rows it returns — likely a missing or "
                "unusable index; check the execution plan before adding one")
    if calls > 1_000_000 and mean_ms < 10:
        return ("very high call volume at low mean latency — candidate for "
                "caching, batching, or connection-pool review")
    if mean_ms > 5_000:
        return ("multi-second mean latency — look at plan shape, spills, "
                "and whether this belongs in a reporting replica")
    return "review execution plan and index coverage for the predicate"


class DBOpsTools:
    """Tool implementations bound to one backend + config + audit log."""

    def __init__(self, config: Config, backend: Backend | None = None):
        self.config = config
        self.backend = backend or make_backend(config)
        self.audit = AuditLogger(config.audit_log_path)

    # -- plumbing -------------------------------------------------------
    def _run(self, tool: str, arguments: dict, fn: Callable[[], dict]) -> dict:
        started = time.monotonic()
        try:
            result = fn()
        except (GuardrailError, BackendError, ToolError) as exc:
            outcome = "denied" if isinstance(exc, GuardrailError) else "error"
            self.audit.log(
                tool=tool, backend=self.backend.name, arguments=arguments,
                outcome=outcome,
                duration_ms=(time.monotonic() - started) * 1000,
                detail=str(exc),
            )
            code = getattr(exc, "code", "tool_error")
            raise ToolError(str(exc), code=code) from exc
        self.audit.log(
            tool=tool, backend=self.backend.name, arguments=arguments,
            outcome="ok", duration_ms=(time.monotonic() - started) * 1000,
        )
        return {
            "tool": tool,
            "backend": self.backend.name,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            **result,
        }

    # -- read tools -----------------------------------------------------
    def health_check(self) -> dict:
        def fn() -> dict:
            health = self.backend.health()
            backups = self.backend.backups()
            connections = self.backend.connections()
            warnings: list[str] = []
            critical: list[str] = []

            stale = _stale_backups(backups)
            for db, age_h in stale.items():
                msg = f"latest successful backup for '{db}' is {age_h:.1f}h old"
                (critical if age_h > 2 * BACKUP_RPO_TARGET_HOURS else warnings).append(msg)

            sessions = connections.get("sessions", [])
            idle_txn = [s for s in sessions if s.get("state") == "idle in transaction"
                        and (s.get("idle_seconds") or 0) > IDLE_IN_TRANSACTION_WARN_SECONDS]
            for s in idle_txn:
                warnings.append(
                    f"session {s['session_id']} idle in transaction for "
                    f"{s['idle_seconds']}s on '{s.get('database_name')}' "
                    f"({s.get('application')}) — holding locks/snapshot"
                )

            max_conn = connections.get("max_connections")
            if max_conn and len(sessions) / max_conn > 0.85:
                critical.append(
                    f"connection utilization {len(sessions)}/{max_conn} (>85%)"
                )

            status = "critical" if critical else "warning" if warnings else "healthy"
            return {
                "status": status,
                "health": health,
                "warnings": warnings,
                "critical": critical,
                "session_count": len(sessions),
            }

        return self._run("health_check", {}, fn)

    def slow_query_digest(self, limit: int = 10) -> dict:
        effective = clamp_limit(limit, self.config)

        def fn() -> dict:
            rows = self.backend.slow_queries(effective)
            digest = []
            for row in rows:
                entry = dict(row)
                entry["fingerprint"] = fingerprint(row.get("query_text"))
                if row.get("query_text"):
                    entry["hint"] = _slow_query_hint(row)
                digest.append(entry)
            return {
                "limit": effective,
                "queries": digest,
                "note": "ranked by total time (calls x mean), not mean alone — "
                        "the top total-time query is where the fleet feels it",
            }

        return self._run("slow_query_digest", {"limit": limit}, fn)

    def backup_status(self) -> dict:
        def fn() -> dict:
            rows = self.backend.backups()
            stale = _stale_backups(rows)
            failures = [r for r in rows if r.get("status") == "failed"]
            return {
                "rpo_target_hours": BACKUP_RPO_TARGET_HOURS,
                "stale_databases": [
                    {"database": db, "latest_success_age_hours": round(age, 1)}
                    for db, age in sorted(stale.items())
                ],
                "recent_failures": failures,
                "backups": rows,
                "assessment": (
                    "all databases within RPO target"
                    if not stale else
                    f"{len(stale)} database(s) beyond the "
                    f"{BACKUP_RPO_TARGET_HOURS:.0f}h RPO target — investigate "
                    "before you need a restore, not during one"
                ),
            }

        return self._run("backup_status", {}, fn)

    def connection_report(self) -> dict:
        def fn() -> dict:
            data = self.backend.connections()
            sessions = data.get("sessions", [])
            by_state: dict[str, int] = {}
            by_application: dict[str, int] = {}
            for s in sessions:
                by_state[s.get("state") or "unknown"] = by_state.get(s.get("state") or "unknown", 0) + 1
                app = s.get("application") or "unknown"
                by_application[app] = by_application.get(app, 0) + 1
            idle = [s for s in sessions if (s.get("state") or "").startswith("idle")]
            longest_idle = max(idle, key=lambda s: s.get("idle_seconds") or 0, default=None)
            max_conn = data.get("max_connections")
            return {
                "total_sessions": len(sessions),
                "max_connections": max_conn,
                "utilization_pct": round(100 * len(sessions) / max_conn, 1) if max_conn else None,
                "peak_connections": data.get("peak_connections"),
                "by_state": by_state,
                "by_application": by_application,
                "longest_idle_session": longest_idle,
                "sessions": sessions,
            }

        return self._run("connection_report", {}, fn)

    def right_sizing_recommendation(self) -> dict:
        def fn() -> dict:
            u = self.backend.utilization()
            rationale: list[str] = []
            recommendation = "keep current size"
            confidence = "low"
            est_saving = None

            cpu_p95 = u.get("cpu_pct_p95")
            mem = u.get("memory_pct_avg")
            instance_class = u.get("instance_class")

            if cpu_p95 is not None and mem is not None:
                confidence = "medium"
                if cpu_p95 < 35 and mem < 50:
                    rationale.append(
                        f"CPU p95 {cpu_p95:.0f}% and memory {mem:.0f}% leave "
                        "headroom for one size down, even at peak"
                    )
                    recommendation = "downsize candidate (one tier)"
                    confidence = "medium-high"
                    if instance_class in _SIZE_LADDER:
                        idx = _SIZE_LADDER.index(instance_class)
                        if idx > 0:
                            smaller = _SIZE_LADDER[idx - 1]
                            est_saving = (
                                _ILLUSTRATIVE_MONTHLY_USD[instance_class]
                                - _ILLUSTRATIVE_MONTHLY_USD[smaller]
                            )
                            rationale.append(
                                f"{instance_class} -> {smaller}: illustrative "
                                f"saving ~${est_saving}/month "
                                f"(~${est_saving * 12}/year) at list-price order "
                                "of magnitude; validate against your pricing"
                            )
                elif cpu_p95 > 80:
                    rationale.append(
                        f"CPU p95 {cpu_p95:.0f}% — sustained saturation risk; "
                        "tune top queries first, then consider one tier up"
                    )
                    recommendation = "upsize candidate (after query tuning)"
                else:
                    rationale.append(
                        f"CPU p95 {cpu_p95:.0f}% / memory {mem:.0f}% sit in a "
                        "healthy band for the current size"
                    )
            else:
                rationale.append(
                    "engine-side signals only (no CPU/memory from the platform "
                    "metrics layer); treat as a prompt to check CloudWatch / "
                    "Azure Monitor / Performance Monitor before resizing"
                )

            used, allocated = u.get("storage_used_gb"), u.get("storage_allocated_gb")
            if used and allocated:
                pct = 100 * used / allocated
                rationale.append(
                    f"storage {used:.0f}GB of {allocated:.0f}GB allocated "
                    f"({pct:.0f}%)"
                    + (" — allocated storage is also a cost lever"
                       if pct < 60 else "")
                )
            peak, max_conn = u.get("peak_connections"), u.get("max_connections")
            if peak and max_conn:
                rationale.append(
                    f"peak connections {peak} of {max_conn} max "
                    f"({100 * peak / max_conn:.0f}%)"
                )

            return {
                "recommendation": recommendation,
                "confidence": confidence,
                "estimated_monthly_saving_usd": est_saving,
                "rationale": rationale,
                "utilization": u,
                "caveat": "right-size on p95 over a full business cycle "
                          "(including month-end/batch peaks), never on averages",
            }

        return self._run("right_sizing_recommendation", {}, fn)

    # -- the one write tool ---------------------------------------------
    def kill_idle_session(
        self,
        session_id: int,
        approval_token: str | None = None,
        dry_run: bool = True,
    ) -> dict:
        """Terminate an idle session. Disabled by default, two-switch gate.

        Even past the gate, ``dry_run`` defaults to True and active sessions
        are refused by the backend. In demo mode the action is simulated.
        """
        arguments = {
            "session_id": session_id,
            "approval_token": approval_token,
            "dry_run": dry_run,
        }

        def fn() -> dict:
            if not isinstance(session_id, int) or isinstance(session_id, bool):
                raise ToolError("session_id must be an integer", code="invalid_argument")
            check_write_gate(self.config, approval_token)
            # Fail closed: no audit record, no mutation.
            recorded = self.audit.log(
                tool="kill_idle_session:intent", backend=self.backend.name,
                arguments=arguments, outcome="ok", duration_ms=0,
                detail="write gate passed; executing" if not dry_run else "dry run",
            )
            if not recorded and self.config.audit_log_path:
                raise ToolError(
                    "audit log is not writable; refusing to execute a write "
                    "that cannot be recorded",
                    code="audit_unavailable",
                )
            if dry_run:
                # Reuse the backend's checks without terminating: in demo
                # mode this is the simulation; on real backends we only
                # report what would happen.
                if self.backend.name == "demo":
                    result = self.backend.kill_idle_session(session_id)
                else:
                    result = {
                        "simulated": True,
                        "action": f"would terminate idle session {session_id} "
                                  "(dry_run=true; nothing executed)",
                    }
                return {"dry_run": True, **result}
            result = self.backend.kill_idle_session(session_id)
            return {"dry_run": False, **result}

        return self._run("kill_idle_session", arguments, fn)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _stale_backups(rows: list[dict]) -> dict[str, float]:
    """Map database -> age (hours) of latest successful backup, if stale.

    Rows without the demo/RDBMS backup shape (e.g. PostgreSQL archiver
    stats) yield no entries rather than false alarms.
    """
    now = datetime.now(timezone.utc)
    latest: dict[str, datetime] = {}
    for row in rows:
        db = row.get("database_name")
        finished = _parse_ts(row.get("finished_at") or row.get("started_at"))
        if not db or finished is None or row.get("status") not in (None, "success"):
            continue
        if db not in latest or finished > latest[db]:
            latest[db] = finished
    return {
        db: (now - finished).total_seconds() / 3600.0
        for db, finished in latest.items()
        if (now - finished).total_seconds() / 3600.0 > BACKUP_RPO_TARGET_HOURS
    }
