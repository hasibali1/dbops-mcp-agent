"""Configuration, read from environment variables only.

Secrets (DSNs, the approval token) come from the environment so they never
land in source control. With no DSN configured the server runs in demo mode
against seeded SQLite data, which is deliberate: a reviewer can clone the
repo and see every tool work with zero setup and zero credentials.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# Hard ceiling regardless of configuration: an LLM asking for a million rows
# should get a bounded answer, not a memory incident.
HARD_MAX_ROWS = 1000
DEFAULT_MAX_ROWS = 100
DEFAULT_STATEMENT_TIMEOUT_MS = 5_000


def _env_bool(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    """Runtime configuration for the agent.

    backend: "demo" | "postgres" | "sqlserver"
    dsn: connection string for the chosen backend (None in demo mode)
    allow_writes: master switch for the write tool (default off)
    approval_token: expected token a caller must present to use the write
        tool; read from DBOPS_APPROVAL_TOKEN, never hard-coded
    """

    backend: str = "demo"
    dsn: str | None = None
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS
    max_rows: int = DEFAULT_MAX_ROWS
    audit_log_path: str | None = "dbops-audit.jsonl"
    allow_writes: bool = False
    approval_token: str | None = None
    force_jsonrpc: bool = False

    @property
    def effective_max_rows(self) -> int:
        return max(1, min(self.max_rows, HARD_MAX_ROWS))

    @classmethod
    def from_env(cls) -> "Config":
        pg_dsn = os.environ.get("DBOPS_PG_DSN") or None
        mssql_dsn = os.environ.get("DBOPS_MSSQL_DSN") or None
        backend = os.environ.get("DBOPS_BACKEND", "").strip().lower()

        if backend not in {"demo", "postgres", "sqlserver"}:
            # Infer from whichever DSN is present; demo is the default.
            if pg_dsn:
                backend = "postgres"
            elif mssql_dsn:
                backend = "sqlserver"
            else:
                backend = "demo"

        dsn = {"postgres": pg_dsn, "sqlserver": mssql_dsn}.get(backend)
        if backend != "demo" and not dsn:
            raise ValueError(
                f"DBOPS_BACKEND={backend} but no DSN is configured "
                f"(set DBOPS_PG_DSN or DBOPS_MSSQL_DSN, or use demo mode)"
            )

        audit = os.environ.get("DBOPS_AUDIT_LOG", "dbops-audit.jsonl").strip()
        return cls(
            backend=backend,
            dsn=dsn,
            statement_timeout_ms=max(
                100, _env_int("DBOPS_STATEMENT_TIMEOUT_MS", DEFAULT_STATEMENT_TIMEOUT_MS)
            ),
            max_rows=_env_int("DBOPS_MAX_ROWS", DEFAULT_MAX_ROWS),
            audit_log_path=None if audit.lower() in {"", "off", "none"} else audit,
            allow_writes=_env_bool("DBOPS_ALLOW_WRITES"),
            approval_token=os.environ.get("DBOPS_APPROVAL_TOKEN") or None,
            force_jsonrpc=_env_bool("DBOPS_FORCE_JSONRPC"),
        )
