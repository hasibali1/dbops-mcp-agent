"""Append-only JSONL audit log of every tool call.

If an agent can touch a database, every touch gets a record: who/what
called which tool, with what arguments (tokens redacted), what the outcome
was, and how long it took. Denied attempts are logged too — they are the
most interesting lines in the file.

Failure policy: a failed audit write blocks the *write* tool (fail closed)
but only warns on read tools, so a full disk cannot take down observability
while it also cannot silently disable accountability for mutations.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REDACTED_KEYS = {"approval_token", "token", "password", "dsn"}
_MAX_ARG_CHARS = 500


def _sanitize(value: Any, key: str = "") -> Any:
    if key.lower() in _REDACTED_KEYS:
        return "***" if value else value
    if isinstance(value, dict):
        return {k: _sanitize(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    if isinstance(value, str) and len(value) > _MAX_ARG_CHARS:
        return value[:_MAX_ARG_CHARS] + "…[truncated]"
    return value


class AuditLogger:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()

    def log(
        self,
        *,
        tool: str,
        backend: str,
        arguments: dict[str, Any],
        outcome: str,  # "ok" | "error" | "denied"
        duration_ms: float,
        detail: str | None = None,
    ) -> bool:
        """Append one audit record. Returns False if the write failed."""
        if self.path is None:
            return True  # auditing explicitly disabled by operator
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "backend": backend,
            "arguments": _sanitize(arguments),
            "outcome": outcome,
            "duration_ms": round(duration_ms, 2),
        }
        if detail:
            record["detail"] = detail[:_MAX_ARG_CHARS]
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, default=str) + "\n")
            return True
        except OSError as exc:
            print(f"dbops-mcp-agent: audit log write failed: {exc}", file=sys.stderr)
            return False
