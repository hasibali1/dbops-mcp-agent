"""Demo-backend tool tests: shapes, assessments, audit, write simulation."""

import json
import os
import tempfile
import unittest

from dbops_mcp_agent.config import Config
from dbops_mcp_agent.tools import DBOpsTools, ToolError, fingerprint


class DemoToolsTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.audit_path = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)
        self.config = Config(backend="demo", audit_log_path=self.audit_path)
        self.tools = DBOpsTools(self.config)

    def tearDown(self):
        os.unlink(self.audit_path)

    def audit_records(self):
        with open(self.audit_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


class TestReadTools(DemoToolsTestCase):
    def test_health_check_warns_about_seeded_problems(self):
        result = self.tools.health_check()
        self.assertEqual(result["backend"], "demo")
        self.assertEqual(result["status"], "warning")
        joined = " ".join(result["warnings"])
        self.assertIn("reporting", joined)          # stale backup
        self.assertIn("idle in transaction", joined)  # session 105
        self.assertEqual(result["critical"], [])

    def test_slow_query_digest_ranked_by_total_time(self):
        result = self.tools.slow_query_digest(limit=3)
        self.assertEqual(len(result["queries"]), 3)
        totals = [q["total_ms"] for q in result["queries"]]
        self.assertEqual(totals, sorted(totals, reverse=True))
        for query in result["queries"]:
            self.assertIn("fingerprint", query)
            self.assertIn("hint", query)
            self.assertNotIn("481516", query["fingerprint"])

    def test_slow_query_digest_limit_is_capped(self):
        result = self.tools.slow_query_digest(limit=100_000)
        self.assertLessEqual(result["limit"], self.config.effective_max_rows)

    def test_backup_status_flags_stale_database(self):
        result = self.tools.backup_status()
        stale = {entry["database"] for entry in result["stale_databases"]}
        self.assertEqual(stale, {"reporting"})
        self.assertEqual(len(result["recent_failures"]), 1)
        self.assertIn("RPO", result["assessment"])

    def test_connection_report_shape(self):
        result = self.tools.connection_report()
        self.assertEqual(result["total_sessions"], 8)
        self.assertEqual(result["by_state"]["idle in transaction"], 1)
        self.assertEqual(result["longest_idle_session"]["session_id"], 106)
        self.assertIsNotNone(result["utilization_pct"])

    def test_right_sizing_recommends_downsize_with_rationale(self):
        result = self.tools.right_sizing_recommendation()
        self.assertIn("downsize", result["recommendation"])
        self.assertGreater(result["estimated_monthly_saving_usd"], 0)
        self.assertTrue(any("CPU p95" in r for r in result["rationale"]))
        self.assertIn("p95", result["caveat"])


class TestWriteTool(DemoToolsTestCase):
    def test_kill_denied_by_default_and_audited(self):
        with self.assertRaises(ToolError) as ctx:
            self.tools.kill_idle_session(session_id=105)
        self.assertEqual(ctx.exception.code, "write_disabled")
        records = self.audit_records()
        self.assertEqual(records[-1]["tool"], "kill_idle_session")
        self.assertEqual(records[-1]["outcome"], "denied")

    def test_kill_simulated_when_gate_passes(self):
        config = Config(
            backend="demo", audit_log_path=self.audit_path,
            allow_writes=True, approval_token="test-token",
        )
        tools = DBOpsTools(config, backend=self.tools.backend)
        result = tools.kill_idle_session(
            session_id=105, approval_token="test-token", dry_run=False
        )
        self.assertTrue(result["simulated"])  # demo never really kills
        self.assertEqual(result["session"]["session_id"], 105)

    def test_kill_active_session_refused_even_with_gate(self):
        config = Config(
            backend="demo", audit_log_path=self.audit_path,
            allow_writes=True, approval_token="test-token",
        )
        tools = DBOpsTools(config, backend=self.tools.backend)
        with self.assertRaises(ToolError):
            tools.kill_idle_session(
                session_id=101, approval_token="test-token", dry_run=False
            )

    def test_audit_log_redacts_approval_token(self):
        config = Config(
            backend="demo", audit_log_path=self.audit_path,
            allow_writes=True, approval_token="test-token",
        )
        tools = DBOpsTools(config, backend=self.tools.backend)
        tools.kill_idle_session(session_id=105, approval_token="test-token")
        with open(self.audit_path, encoding="utf-8") as fh:
            self.assertNotIn("test-token", fh.read())

    def test_every_call_is_audited(self):
        self.tools.health_check()
        self.tools.backup_status()
        records = self.audit_records()
        self.assertEqual([r["tool"] for r in records],
                         ["health_check", "backup_status"])
        self.assertTrue(all(r["outcome"] == "ok" for r in records))
        self.assertTrue(all("duration_ms" in r for r in records))


class TestFingerprint(unittest.TestCase):
    def test_literals_become_placeholders(self):
        self.assertEqual(
            fingerprint("SELECT * FROM t WHERE id = 42 AND name = 'x'"),
            "SELECT * FROM t WHERE id = ? AND name = ?",
        )

    def test_in_list_collapses(self):
        self.assertEqual(
            fingerprint("SELECT * FROM t WHERE id IN (1, 2, 3)"),
            "SELECT * FROM t WHERE id IN (?)",
        )


class TestConfigDefaults(unittest.TestCase):
    def test_demo_is_default_without_dsn(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("DBOPS_")}
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        try:
            config = Config.from_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(config.backend, "demo")
        self.assertFalse(config.allow_writes)
        self.assertIsNone(config.approval_token)


if __name__ == "__main__":
    unittest.main()
