"""Guardrail tests: the write-rejection suite is the headline."""

import unittest

from dbops_mcp_agent.config import Config
from dbops_mcp_agent.guardrails import (
    GuardrailError,
    WriteDisabledError,
    cap_rows,
    check_write_gate,
    clamp_limit,
    validate_readonly_sql,
)


class TestValidateReadonlySql(unittest.TestCase):
    def assert_allowed(self, sql):
        self.assertEqual(validate_readonly_sql(sql), sql)

    def assert_rejected(self, sql):
        with self.assertRaises(GuardrailError, msg=sql):
            validate_readonly_sql(sql)

    def test_plain_select_allowed(self):
        self.assert_allowed("SELECT id, name FROM orders WHERE id = 1")

    def test_trailing_semicolon_allowed(self):
        self.assert_allowed("SELECT 1;")

    def test_with_select_allowed(self):
        self.assert_allowed(
            "WITH recent AS (SELECT * FROM orders) SELECT COUNT(*) FROM recent"
        )

    def test_explain_select_allowed(self):
        self.assert_allowed("EXPLAIN SELECT * FROM orders")

    def test_keyword_inside_string_literal_allowed(self):
        self.assert_allowed("SELECT * FROM notes WHERE body = 'please delete this'")

    def test_keyword_inside_quoted_identifier_allowed(self):
        self.assert_allowed('SELECT "delete" FROM flags')

    def test_writes_rejected(self):
        for sql in [
            "INSERT INTO orders VALUES (1)",
            "UPDATE orders SET total = 0",
            "DELETE FROM orders",
            "DROP TABLE orders",
            "ALTER TABLE orders ADD COLUMN x INT",
            "TRUNCATE TABLE orders",
            "CREATE TABLE x (id INT)",
            "MERGE INTO orders USING staging ON orders.id = staging.id "
            "WHEN MATCHED THEN UPDATE SET total = 0",
            "GRANT SELECT ON orders TO PUBLIC",
            "COPY orders TO '/tmp/orders.csv'",
            "SELECT * INTO new_table FROM orders",
            "EXEC xp_cmdshell 'whoami'",
            "EXECUTE sp_who2",
            "KILL 105",
            "VACUUM FULL orders",
        ]:
            self.assert_rejected(sql)

    def test_comment_obfuscated_writes_rejected(self):
        for sql in [
            "/* harmless */ DELETE FROM orders",
            "-- just a comment\nDELETE FROM orders",
            "/* outer /* nested */ still comment */ DROP TABLE orders",
            "WITH x AS (DELETE FROM orders RETURNING id) SELECT * FROM x",
            "WITH x AS (UPDATE orders SET total = 0 RETURNING id) SELECT * FROM x",
        ]:
            self.assert_rejected(sql)

    def test_multi_statement_rejected(self):
        self.assert_rejected("SELECT 1; DELETE FROM orders")
        self.assert_rejected("SELECT 1;;")
        self.assert_rejected("SELECT * FROM orders; SELECT * FROM billing")

    def test_explain_analyze_rejected(self):
        self.assert_rejected("EXPLAIN ANALYZE DELETE FROM orders")
        self.assert_rejected("EXPLAIN ANALYZE SELECT * FROM orders")

    def test_empty_and_garbage_rejected(self):
        for sql in ["", "   ", "-- only a comment", "/* only a comment */",
                    "SEL/**/ECT * FROM orders", "SHOW TABLES"]:
            self.assert_rejected(sql)


class TestRowCaps(unittest.TestCase):
    def test_clamp_limit(self):
        config = Config(max_rows=50)
        self.assertEqual(clamp_limit(10, config), 10)
        self.assertEqual(clamp_limit(10_000, config), 50)
        self.assertEqual(clamp_limit(0, config), 1)
        self.assertEqual(clamp_limit(-5, config), 1)
        self.assertEqual(clamp_limit(None, config), 10)

    def test_hard_cap_cannot_be_configured_away(self):
        config = Config(max_rows=10_000_000)
        self.assertEqual(config.effective_max_rows, 1000)
        self.assertEqual(clamp_limit(10_000_000, config), 1000)

    def test_cap_rows_truncates_and_reports(self):
        config = Config(max_rows=3)
        rows, truncated = cap_rows([{"i": i} for i in range(10)], config)
        self.assertEqual(len(rows), 3)
        self.assertTrue(truncated)
        rows, truncated = cap_rows([{"i": 1}], config)
        self.assertEqual(len(rows), 1)
        self.assertFalse(truncated)


class TestWriteGate(unittest.TestCase):
    def test_disabled_by_default(self):
        with self.assertRaises(WriteDisabledError):
            check_write_gate(Config(), "anything")

    def test_flag_without_token_configured(self):
        with self.assertRaises(WriteDisabledError):
            check_write_gate(Config(allow_writes=True), "anything")

    def test_token_without_flag(self):
        config = Config(allow_writes=False, approval_token="s3cret-token")
        with self.assertRaises(WriteDisabledError):
            check_write_gate(config, "s3cret-token")

    def test_wrong_token_rejected(self):
        config = Config(allow_writes=True, approval_token="s3cret-token")
        with self.assertRaises(WriteDisabledError):
            check_write_gate(config, "wrong")
        with self.assertRaises(WriteDisabledError):
            check_write_gate(config, None)

    def test_both_switches_pass(self):
        config = Config(allow_writes=True, approval_token="s3cret-token")
        check_write_gate(config, "s3cret-token")  # must not raise


if __name__ == "__main__":
    unittest.main()
