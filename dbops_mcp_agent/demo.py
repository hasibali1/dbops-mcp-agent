"""CLI demo: exercise every tool against seeded demo data.

A reviewer should not need an MCP client to see this work. The demo also
walks the write gate in public: first the denial (default posture), then a
simulated kill with both switches on, clearly labelled as simulation.
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile

from .config import Config
from .tools import DBOpsTools, ToolError


def _print(title: str, payload: dict) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")
    print(json.dumps(payload, indent=2, default=str))


def run_demo() -> int:
    # Demo audit log goes to a temp file so the demo never litters the repo,
    # but we print the path so the reviewer can inspect the JSONL records.
    audit_path = os.path.join(tempfile.gettempdir(), "dbops-demo-audit.jsonl")
    config = Config(backend="demo", audit_log_path=audit_path)
    tools = DBOpsTools(config)

    print("dbops-mcp-agent demo — seeded fictional estate, no credentials, "
          "no network.")
    _print("1. health_check", tools.health_check())
    _print("2. slow_query_digest(limit=3)", tools.slow_query_digest(limit=3))
    _print("3. backup_status", tools.backup_status())
    _print("4. connection_report", tools.connection_report())
    _print("5. right_sizing_recommendation", tools.right_sizing_recommendation())

    print(f"\n{'=' * 72}\n6. kill_idle_session — the write gate\n{'=' * 72}")
    print("Default posture (writes disabled, no token):")
    try:
        tools.kill_idle_session(session_id=105)
        print("  UNEXPECTED: write was not denied")
        return 1
    except ToolError as exc:
        print(f"  denied as designed [{exc.code}]: {exc}")

    # Both switches on, in-process only, demo backend: simulated, and the
    # token here is a throwaway demo value, not a credential.
    demo_token = "demo-approval-token"
    enabled = dataclasses.replace(
        config, allow_writes=True, approval_token=demo_token
    )
    enabled_tools = DBOpsTools(enabled, backend=tools.backend)
    _print(
        "With DBOPS_ALLOW_WRITES=1 + approval token + dry_run (simulated):",
        enabled_tools.kill_idle_session(
            session_id=105, approval_token=demo_token, dry_run=True
        ),
    )

    print(f"\nAudit log (JSONL, one record per call incl. the denial): "
          f"{audit_path}")
    print("Demo complete. Run the MCP server with: python -m dbops_mcp_agent")
    return 0
