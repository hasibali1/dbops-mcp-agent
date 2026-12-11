"""MCP protocol tests over the built-in JSON-RPC stdio transport.

The subprocess test pipes a real initialize / tools/list / tools/call
sequence into `python -m dbops_mcp_agent` exactly as an MCP client would.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from dbops_mcp_agent.config import Config
from dbops_mcp_agent.server import JsonRpcServer, TOOL_SPECS
from dbops_mcp_agent.tools import DBOpsTools

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_server():
    fd, audit_path = tempfile.mkstemp(suffix=".jsonl")
    os.close(fd)
    config = Config(backend="demo", audit_log_path=audit_path)
    return JsonRpcServer(DBOpsTools(config)), audit_path


class TestJsonRpcDispatch(unittest.TestCase):
    def setUp(self):
        self.server, self.audit_path = make_server()

    def tearDown(self):
        os.unlink(self.audit_path)

    def test_initialize_negotiates_protocol(self):
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}},
        })
        self.assertEqual(response["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(response["result"]["serverInfo"]["name"], "dbops-mcp-agent")

    def test_notification_gets_no_reply(self):
        self.assertIsNone(self.server.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ))

    def test_ping(self):
        response = self.server.handle(
            {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {}}
        )
        self.assertEqual(response["result"], {})

    def test_tools_list_matches_catalogue(self):
        response = self.server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        names = [t["name"] for t in response["result"]["tools"]]
        self.assertEqual(names, [spec["name"] for spec in TOOL_SPECS])
        self.assertIn("kill_idle_session", names)

    def test_tools_call_health_check(self):
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "health_check", "arguments": {}},
        })
        result = response["result"]
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["status"], "warning")

    def test_tools_call_write_denial_is_error_result_not_crash(self):
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "kill_idle_session",
                       "arguments": {"session_id": 105}},
        })
        result = response["result"]
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["code"], "write_disabled")

    def test_unknown_method_and_tool(self):
        response = self.server.handle(
            {"jsonrpc": "2.0", "id": 5, "method": "nope", "params": {}}
        )
        self.assertEqual(response["error"]["code"], -32601)
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "drop_everything", "arguments": {}},
        })
        self.assertTrue(response["result"]["isError"])


class TestStdioSubprocess(unittest.TestCase):
    def test_full_mcp_handshake_over_stdio(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "backup_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "ping", "params": {}},
        ]
        env = {**os.environ, "DBOPS_FORCE_JSONRPC": "1",
               "DBOPS_AUDIT_LOG": os.path.join(tempfile.gettempdir(),
                                               "dbops-test-audit.jsonl")}
        proc = subprocess.run(
            [sys.executable, "-m", "dbops_mcp_agent"],
            input="\n".join(json.dumps(m) for m in messages) + "\n",
            capture_output=True, text=True, timeout=30,
            cwd=REPO_ROOT, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])
        self.assertEqual(
            responses[0]["result"]["serverInfo"]["name"], "dbops-mcp-agent"
        )
        self.assertEqual(len(responses[1]["result"]["tools"]), 6)
        payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(payload["tool"], "backup_status")


if __name__ == "__main__":
    unittest.main()
