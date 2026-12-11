"""MCP transport: official SDK when available, JSON-RPC fallback otherwise.

Design choice, stated plainly: the official ``mcp`` Python SDK is the
preferred transport and is used automatically when installed
(``pip install 'dbops-mcp-agent[mcp]'``). But a reviewer should be able to
clone this repo and run it with nothing but the standard library, so the
server also speaks newline-delimited JSON-RPC 2.0 over stdio directly —
the MCP wire format — implementing initialize, ping, tools/list, and
tools/call. Both paths dispatch to the exact same tool implementations,
and both are covered by smoke tests. Set DBOPS_FORCE_JSONRPC=1 to pin the
fallback.

stdout is the protocol channel; all diagnostics go to stderr.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from . import __version__
from .config import Config
from .tools import DBOpsTools, ToolError

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "dbops-mcp-agent"

# Tool catalogue: single source of truth for tools/list and SDK registration.
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "health_check",
        "description": "Overall database health: engine metrics, stale-backup "
                       "and idle-in-transaction warnings, connection pressure. "
                       "Read-only.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "slow_query_digest",
        "description": "Top queries by total execution time with fingerprints "
                       "and tuning hints. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "default": 10,
                          "description": "max queries to return (row-capped server-side)"}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "backup_status",
        "description": "Backup freshness per database against a 24h RPO target, "
                       "plus recent failures. Read-only.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "connection_report",
        "description": "Sessions by state and application, longest idle session, "
                       "connection utilization. Read-only.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "right_sizing_recommendation",
        "description": "Evidence-based right-sizing assessment from CPU/memory/"
                       "storage/connection utilization, with rationale and "
                       "illustrative savings. Read-only.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kill_idle_session",
        "description": "WRITE TOOL, disabled by default. Terminate one idle "
                       "session. Requires DBOPS_ALLOW_WRITES=1 on the server "
                       "AND a matching approval_token, defaults to dry_run, "
                       "and refuses active sessions. Simulated in demo mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "integer"},
                "approval_token": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
]


def dispatch(tools: DBOpsTools, name: str, arguments: dict[str, Any]) -> dict:
    """Call a tool by name; raises ToolError for unknown/invalid calls."""
    handlers = {
        "health_check": lambda a: tools.health_check(),
        "slow_query_digest": lambda a: tools.slow_query_digest(limit=a.get("limit", 10)),
        "backup_status": lambda a: tools.backup_status(),
        "connection_report": lambda a: tools.connection_report(),
        "right_sizing_recommendation": lambda a: tools.right_sizing_recommendation(),
        "kill_idle_session": lambda a: tools.kill_idle_session(
            session_id=a.get("session_id"),
            approval_token=a.get("approval_token"),
            dry_run=a.get("dry_run", True),
        ),
    }
    if name not in handlers:
        raise ToolError(f"unknown tool: {name}", code="unknown_tool")
    return handlers[name](arguments or {})


def _tool_result(payload: dict, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}],
        "structuredContent": payload,
        "isError": is_error,
    }


# ---------------------------------------------------------------------------
# Hand-rolled JSON-RPC 2.0 over stdio (zero dependencies)
# ---------------------------------------------------------------------------

class JsonRpcServer:
    def __init__(self, tools: DBOpsTools):
        self.tools = tools

    def handle(self, message: dict) -> dict | None:
        """Handle one JSON-RPC message; None means notification (no reply)."""
        method = message.get("method", "")
        msg_id = message.get("id")
        params = message.get("params") or {}

        if msg_id is None:  # notification, e.g. notifications/initialized
            return None

        def ok(result: Any) -> dict:
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}

        def err(code: int, text: str) -> dict:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": code, "message": text}}

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS \
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            return ok({
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": "Safe database operations. Read-only by default; "
                                "the one write tool is disabled unless the "
                                "operator enables it and you present an "
                                "approval token.",
            })
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": TOOL_SPECS})
        if method == "tools/call":
            name = params.get("name", "")
            arguments = params.get("arguments") or {}
            try:
                return ok(_tool_result(dispatch(self.tools, name, arguments)))
            except ToolError as exc:
                # Tool-level failures (including guardrail denials) are
                # results with isError=true, per MCP convention — the model
                # should see and reason about the denial, not crash.
                return ok(_tool_result(
                    {"error": str(exc), "code": exc.code, "tool": name},
                    is_error=True,
                ))
        return err(-32601, f"method not found: {method}")

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = {"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32700, "message": "parse error"}}
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()
                continue
            response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, default=str) + "\n")
                stdout.flush()


# ---------------------------------------------------------------------------
# Official SDK transport (preferred when installed)
# ---------------------------------------------------------------------------

def _serve_with_sdk(tools: DBOpsTools) -> bool:
    """Run via the official mcp SDK. Returns False if it is not importable."""
    try:
        try:
            from mcp.server.mcpserver import MCPServer as _Server  # SDK v2
        except ImportError:
            from mcp.server.fastmcp import FastMCP as _Server  # SDK v1
    except ImportError:
        return False

    descriptions = {spec["name"]: spec["description"] for spec in TOOL_SPECS}
    server = _Server(SERVER_NAME, version=__version__)

    def _call(name: str, arguments: dict) -> dict:
        try:
            return dispatch(tools, name, arguments)
        except ToolError as exc:
            # Return the denial as a structured payload rather than raising:
            # the SDK masks exception messages ("Error executing tool ..."),
            # and the model needs to *see* why a write was denied to reason
            # about it. The JSON-RPC transport additionally sets isError.
            return {"error": str(exc), "code": exc.code, "tool": name}

    @server.tool(description=descriptions["health_check"])
    def health_check() -> dict:
        return _call("health_check", {})

    @server.tool(description=descriptions["slow_query_digest"])
    def slow_query_digest(limit: int = 10) -> dict:
        return _call("slow_query_digest", {"limit": limit})

    @server.tool(description=descriptions["backup_status"])
    def backup_status() -> dict:
        return _call("backup_status", {})

    @server.tool(description=descriptions["connection_report"])
    def connection_report() -> dict:
        return _call("connection_report", {})

    @server.tool(description=descriptions["right_sizing_recommendation"])
    def right_sizing_recommendation() -> dict:
        return _call("right_sizing_recommendation", {})

    @server.tool(description=descriptions["kill_idle_session"])
    def kill_idle_session(session_id: int, approval_token: str = "",
                          dry_run: bool = True) -> dict:
        return _call("kill_idle_session", {
            "session_id": session_id,
            "approval_token": approval_token or None,
            "dry_run": dry_run,
        })

    print(f"{SERVER_NAME}: serving via official mcp SDK "
          f"(backend={tools.backend.name})", file=sys.stderr)
    server.run(transport="stdio")
    return True


def serve(config: Config) -> None:
    tools = DBOpsTools(config)
    if not config.force_jsonrpc and _serve_with_sdk(tools):
        return
    print(f"{SERVER_NAME}: serving via built-in JSON-RPC stdio transport "
          f"(backend={tools.backend.name})", file=sys.stderr)
    JsonRpcServer(tools).serve()
