"""Database backends behind one interface.

Three implementations:

- ``DemoBackend`` — SQLite with seeded, clearly fictional data. Default
  when no DSN is configured, so the project runs with zero setup.
- ``PostgresBackend`` — psycopg (optional dependency), read-only session,
  statement timeout, ``pg_stat_statements`` digest when available.
- ``SqlServerBackend`` — pyodbc (optional dependency), DMV-based queries
  in the style I have used for SQL Server estates for years.

Every read goes through ``validate_readonly_sql`` and the row cap, including
the backends' own catalog queries. That is intentional: the guardrail is
exercised on every call, not just in tests.
"""

from __future__ import annotations

import sqlite3
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .guardrails import cap_rows, validate_readonly_sql


class BackendError(Exception):
    code = "backend_error"


class Backend(ABC):
    name = "abstract"

    def __init__(self, config: Config):
        self.config = config

    # -- low-level ------------------------------------------------------
    @abstractmethod
    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Execute one already-validated read-only statement."""

    def run_readonly(self, sql: str, params: tuple = ()) -> tuple[list[dict], bool]:
        """Validate, execute, and row-cap a read-only statement."""
        validate_readonly_sql(sql)
        rows = self._query(sql, params)
        return cap_rows(rows, self.config)

    # -- tool data ------------------------------------------------------
    @abstractmethod
    def health(self) -> dict[str, Any]: ...

    @abstractmethod
    def slow_queries(self, limit: int) -> list[dict[str, Any]]: ...

    @abstractmethod
    def backups(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def connections(self) -> dict[str, Any]: ...

    @abstractmethod
    def utilization(self) -> dict[str, Any]: ...

    @abstractmethod
    def kill_idle_session(self, session_id: int) -> dict[str, Any]:
        """Terminate one idle session. Only called after the write gate."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Demo backend (SQLite, seeded fictional data)
# ---------------------------------------------------------------------------

class DemoBackend(Backend):
    """In-memory SQLite seeded with a plausible mid-size estate.

    Timestamps are generated relative to startup so backup freshness and
    idle-session ages look sane whenever a reviewer runs it. One backup is
    deliberately stale and one session is idle-in-transaction, so the
    health check has something honest to warn about.
    """

    name = "demo"

    def __init__(self, config: Config):
        super().__init__(config)
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._seed()

    def _seed(self) -> None:
        now = _utcnow()
        iso = lambda dt: dt.isoformat()  # noqa: E731
        cur = self._conn.cursor()
        cur.executescript(
            """
            CREATE TABLE slow_queries (
                query_text TEXT, calls INTEGER, mean_ms REAL, total_ms REAL,
                rows_examined INTEGER, rows_returned INTEGER, database_name TEXT
            );
            CREATE TABLE backups (
                database_name TEXT, backup_type TEXT, started_at TEXT,
                finished_at TEXT, status TEXT, size_gb REAL
            );
            CREATE TABLE sessions (
                session_id INTEGER, username TEXT, database_name TEXT,
                state TEXT, idle_seconds INTEGER, wait_event TEXT,
                application TEXT
            );
            CREATE TABLE instance_metrics (
                instance_class TEXT, engine TEXT, cpu_pct_avg REAL,
                cpu_pct_p95 REAL, memory_pct_avg REAL, storage_used_gb REAL,
                storage_allocated_gb REAL, max_connections INTEGER,
                peak_connections INTEGER, iops_avg REAL, iops_provisioned REAL
            );
            """
        )
        cur.executemany(
            "INSERT INTO slow_queries VALUES (?,?,?,?,?,?,?)",
            [
                ("SELECT * FROM orders WHERE customer_id = 481516 AND status = 'open' ORDER BY created_at DESC",
                 182_400, 412.6, 75_258_240, 9_840_000, 182_400, "orders"),
                ("SELECT o.id, SUM(li.amount) FROM orders o JOIN line_items li ON li.order_id = o.id WHERE o.region = 'us-east' GROUP BY o.id",
                 9_120, 2_840.0, 25_900_800, 412_000_000, 9_120, "orders"),
                ("UPDATE inventory SET quantity = quantity - 1 WHERE sku = 'SKU-1001'",
                 2_410_000, 6.8, 16_388_000, 2_410_000, 2_410_000, "inventory"),
                ("SELECT * FROM audit_events WHERE actor = 'svc-reporting' AND created_at > '2026-01-01'",
                 640, 9_310.0, 5_958_400, 88_000_000, 12_800, "billing"),
                ("SELECT COUNT(*) FROM sessions WHERE expires_at < now()",
                 86_400, 58.2, 5_028_480, 86_400_000, 86_400, "identity"),
            ],
        )
        cur.executemany(
            "INSERT INTO backups VALUES (?,?,?,?,?,?)",
            [
                ("orders", "full", iso(now - timedelta(hours=5)), iso(now - timedelta(hours=4, minutes=12)), "success", 412.5),
                ("orders", "log", iso(now - timedelta(minutes=14)), iso(now - timedelta(minutes=13)), "success", 2.1),
                ("billing", "full", iso(now - timedelta(hours=7)), iso(now - timedelta(hours=6, minutes=20)), "success", 188.0),
                ("billing", "log", iso(now - timedelta(minutes=9)), iso(now - timedelta(minutes=8)), "success", 0.9),
                ("inventory", "full", iso(now - timedelta(hours=6)), iso(now - timedelta(hours=5, minutes=31)), "success", 96.4),
                ("identity", "full", iso(now - timedelta(hours=8)), iso(now - timedelta(hours=7, minutes=44)), "success", 41.2),
                # Deliberately stale: the health check should flag this.
                ("reporting", "full", iso(now - timedelta(hours=31)), iso(now - timedelta(hours=30, minutes=5)), "success", 640.0),
                ("reporting", "full", iso(now - timedelta(hours=7)), iso(now - timedelta(hours=6, minutes=58)), "failed", 0.0),
            ],
        )
        cur.executemany(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
            [
                (101, "app_orders", "orders", "active", 0, None, "orders-api"),
                (102, "app_orders", "orders", "idle", 42, None, "orders-api"),
                (103, "app_orders", "orders", "idle", 18, None, "orders-api"),
                (104, "app_billing", "billing", "active", 0, "IO:DataFileRead", "billing-worker"),
                (105, "svc_reporting", "reporting", "idle in transaction", 5_400, None, "nightly-etl"),
                (106, "app_identity", "identity", "idle", 7_200, None, "identity-api"),
                (107, "app_inventory", "inventory", "active", 0, "Lock:transactionid", "inventory-api"),
                (108, "readonly_analyst", "reporting", "idle", 900, None, "bi-tool"),
            ],
        )
        cur.execute(
            "INSERT INTO instance_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("db.r6g.2xlarge", "postgres-15 (demo)", 14.0, 31.0, 38.0,
             1_240.0, 2_000.0, 1_000, 214, 3_100.0, 12_000.0),
        )
        self._conn.commit()

    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        # Statement timeout via SQLite progress handler: abort once the
        # deadline passes. (The demo queries are trivial; the mechanism is
        # the point, and it mirrors the real backends' timeouts.)
        deadline = time.monotonic() + self.config.statement_timeout_ms / 1000.0
        self._conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 10_000
        )
        try:
            cur = self._conn.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
        except sqlite3.Error as exc:
            raise BackendError(f"demo query failed: {exc}") from exc
        finally:
            self._conn.set_progress_handler(None, 0)

    def health(self) -> dict[str, Any]:
        metrics, _ = self.run_readonly("SELECT * FROM instance_metrics")
        m = metrics[0]
        return {
            "engine": m["engine"],
            "instance_class": m["instance_class"],
            "cpu_pct_avg": m["cpu_pct_avg"],
            "cpu_pct_p95": m["cpu_pct_p95"],
            "memory_pct_avg": m["memory_pct_avg"],
            "storage_used_gb": m["storage_used_gb"],
            "storage_allocated_gb": m["storage_allocated_gb"],
            "note": "demo data (seeded SQLite); connect a real backend for live values",
        }

    def slow_queries(self, limit: int) -> list[dict[str, Any]]:
        rows, _ = self.run_readonly(
            "SELECT query_text, calls, mean_ms, total_ms, rows_examined,"
            " rows_returned, database_name FROM slow_queries"
            " ORDER BY total_ms DESC LIMIT ?",
            (limit,),
        )
        return rows

    def backups(self) -> list[dict[str, Any]]:
        rows, _ = self.run_readonly(
            "SELECT database_name, backup_type, started_at, finished_at,"
            " status, size_gb FROM backups ORDER BY database_name, started_at DESC"
        )
        return rows

    def connections(self) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT session_id, username, database_name, state, idle_seconds,"
            " wait_event, application FROM sessions ORDER BY idle_seconds DESC"
        )
        metrics, _ = self.run_readonly(
            "SELECT max_connections, peak_connections FROM instance_metrics"
        )
        return {"sessions": rows, **metrics[0]}

    def utilization(self) -> dict[str, Any]:
        rows, _ = self.run_readonly("SELECT * FROM instance_metrics")
        return rows[0]

    def kill_idle_session(self, session_id: int) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT session_id, username, database_name, state, idle_seconds,"
            " application FROM sessions WHERE session_id = ?",
            (session_id,),
        )
        if not rows:
            raise BackendError(f"session {session_id} not found")
        session = rows[0]
        if session["state"] == "active":
            raise BackendError(
                f"session {session_id} is active; refusing to kill a running session"
            )
        # Demo mode never actually terminates anything.
        return {
            "simulated": True,
            "session": session,
            "action": f"would terminate idle session {session_id} "
                      f"({session['username']} on {session['database_name']}, "
                      f"idle {session['idle_seconds']}s)",
        }


# ---------------------------------------------------------------------------
# PostgreSQL backend (psycopg, optional)
# ---------------------------------------------------------------------------

class PostgresBackend(Backend):
    name = "postgres"

    def __init__(self, config: Config):
        super().__init__(config)
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            raise BackendError(
                "psycopg is not installed; run: pip install 'dbops-mcp-agent[postgres]'"
            ) from exc
        self._psycopg = psycopg

    def _connect(self):
        # Read-only + statement timeout are set at the session level, so
        # even a validator bug cannot turn into a write on this connection.
        options = (
            f"-c default_transaction_read_only=on"
            f" -c statement_timeout={self.config.statement_timeout_ms}"
            f" -c application_name=dbops-mcp-agent"
        )
        return self._psycopg.connect(self.config.dsn, options=options, autocommit=True)

    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    cols = [d.name for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as exc:  # psycopg errors vary by version
            raise BackendError(f"postgres query failed: {exc}") from exc

    def health(self) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT version() AS engine,"
            " pg_database_size(current_database()) / 1073741824.0 AS database_size_gb,"
            " (SELECT count(*) FROM pg_stat_activity) AS total_sessions,"
            " (SELECT count(*) FROM pg_locks WHERE NOT granted) AS ungranted_locks,"
            " pg_is_in_recovery() AS is_replica"
        )
        return rows[0] if rows else {}

    def slow_queries(self, limit: int) -> list[dict[str, Any]]:
        # pg_stat_statements may not be installed; degrade honestly.
        check, _ = self.run_readonly(
            "SELECT count(*) AS n FROM pg_extension WHERE extname = 'pg_stat_statements'"
        )
        if not check or check[0]["n"] == 0:
            return [{
                "query_text": None,
                "note": "pg_stat_statements extension is not installed; "
                        "enable it for a slow-query digest",
            }]
        rows, _ = self.run_readonly(
            "SELECT query AS query_text, calls,"
            " mean_exec_time AS mean_ms, total_exec_time AS total_ms,"
            " rows AS rows_returned, dbid::text AS database_name"
            " FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT %s",
            (limit,),
        )
        for row in rows:
            row.setdefault("rows_examined", None)
        return rows

    def backups(self) -> list[dict[str, Any]]:
        # Managed backups (e.g. RDS snapshots) live outside the engine; what
        # the engine can attest to is WAL archiving health.
        rows, _ = self.run_readonly(
            "SELECT archived_count, failed_count, last_archived_time,"
            " last_failed_time FROM pg_stat_archiver"
        )
        return rows

    def connections(self) -> dict[str, Any]:
        sessions, _ = self.run_readonly(
            "SELECT pid AS session_id, usename AS username, datname AS database_name,"
            " state, EXTRACT(EPOCH FROM (now() - state_change))::bigint AS idle_seconds,"
            " wait_event, application_name AS application"
            " FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
            " ORDER BY idle_seconds DESC NULLS LAST"
        )
        limits, _ = self.run_readonly(
            "SELECT current_setting('max_connections')::int AS max_connections"
        )
        return {"sessions": sessions, **(limits[0] if limits else {})}

    def utilization(self) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT pg_database_size(current_database()) / 1073741824.0 AS storage_used_gb,"
            " (SELECT count(*) FROM pg_stat_activity) AS peak_connections,"
            " current_setting('max_connections')::int AS max_connections"
        )
        data = rows[0] if rows else {}
        data["note"] = (
            "CPU/memory/IOPS live in the platform metrics layer (e.g. CloudWatch), "
            "not in the engine; right-sizing uses storage + connection signals here"
        )
        return data

    def kill_idle_session(self, session_id: int) -> dict[str, Any]:
        check, _ = self.run_readonly(
            "SELECT pid AS session_id, usename AS username, datname AS database_name,"
            " state FROM pg_stat_activity WHERE pid = %s",
            (session_id,),
        )
        if not check:
            raise BackendError(f"session {session_id} not found")
        if check[0]["state"] == "active":
            raise BackendError(
                f"session {session_id} is active; refusing to kill a running session"
            )
        # The one deliberate write in the codebase. It does not go through
        # run_readonly, it is only reachable past the write gate, and it
        # uses a dedicated non-read-only connection.
        with self._psycopg.connect(self.config.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s)", (session_id,))
                terminated = bool(cur.fetchone()[0])
        return {"simulated": False, "session": check[0], "terminated": terminated}


# ---------------------------------------------------------------------------
# SQL Server backend (pyodbc, optional)
# ---------------------------------------------------------------------------

class SqlServerBackend(Backend):
    name = "sqlserver"

    def __init__(self, config: Config):
        super().__init__(config)
        try:
            import pyodbc  # noqa: F401
        except ImportError as exc:
            raise BackendError(
                "pyodbc is not installed; run: pip install 'dbops-mcp-agent[sqlserver]'"
            ) from exc
        self._pyodbc = pyodbc

    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        try:
            with self._pyodbc.connect(self.config.dsn, timeout=10) as conn:
                cur = conn.cursor()
                cur.timeout = max(1, self.config.statement_timeout_ms // 1000)
                cur.execute(sql, params)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as exc:
            raise BackendError(f"sqlserver query failed: {exc}") from exc

    def health(self) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT @@VERSION AS engine,"
            " (SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE is_user_process = 1)"
            "   AS total_sessions,"
            " (SELECT COUNT(*) FROM sys.dm_tran_locks WHERE request_status = 'WAIT')"
            "   AS ungranted_locks"
        )
        return rows[0] if rows else {}

    def slow_queries(self, limit: int) -> list[dict[str, Any]]:
        rows, _ = self.run_readonly(
            "SELECT TOP (?) SUBSTRING(t.text, 1, 500) AS query_text,"
            " qs.execution_count AS calls,"
            " qs.total_elapsed_time / 1000.0 / qs.execution_count AS mean_ms,"
            " qs.total_elapsed_time / 1000.0 AS total_ms,"
            " qs.total_rows AS rows_returned,"
            " DB_NAME(t.dbid) AS database_name"
            " FROM sys.dm_exec_query_stats qs"
            " CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) t"
            " ORDER BY qs.total_elapsed_time DESC",
            (limit,),
        )
        for row in rows:
            row.setdefault("rows_examined", None)
        return rows

    def backups(self) -> list[dict[str, Any]]:
        rows, _ = self.run_readonly(
            "SELECT database_name,"
            " CASE type WHEN 'D' THEN 'full' WHEN 'I' THEN 'differential'"
            "      WHEN 'L' THEN 'log' ELSE type END AS backup_type,"
            " backup_start_date AS started_at, backup_finish_date AS finished_at,"
            " 'success' AS status,"
            " backup_size / 1073741824.0 AS size_gb"
            " FROM msdb.dbo.backupset"
            " WHERE backup_finish_date >= DATEADD(day, -7, SYSDATETIME())"
            " ORDER BY database_name, backup_start_date DESC"
        )
        return rows

    def connections(self) -> dict[str, Any]:
        sessions, _ = self.run_readonly(
            "SELECT s.session_id, s.login_name AS username,"
            " DB_NAME(s.database_id) AS database_name, s.status AS state,"
            " DATEDIFF(second, s.last_request_end_time, SYSDATETIME()) AS idle_seconds,"
            " r.wait_type AS wait_event, s.program_name AS application"
            " FROM sys.dm_exec_sessions s"
            " LEFT JOIN sys.dm_exec_requests r ON r.session_id = s.session_id"
            " WHERE s.is_user_process = 1 AND s.session_id <> @@SPID"
            " ORDER BY idle_seconds DESC"
        )
        return {"sessions": sessions, "max_connections": 32767}

    def utilization(self) -> dict[str, Any]:
        rows, _ = self.run_readonly(
            "SELECT SUM(size) * 8.0 / 1048576.0 AS storage_used_gb"
            " FROM sys.master_files"
        )
        data = rows[0] if rows else {}
        data["note"] = (
            "CPU/memory/IOPS live in the platform metrics layer, not in DMVs "
            "alone; right-sizing uses storage + connection signals here"
        )
        return data

    def kill_idle_session(self, session_id: int) -> dict[str, Any]:
        check, _ = self.run_readonly(
            "SELECT s.session_id, s.login_name AS username,"
            " DB_NAME(s.database_id) AS database_name, s.status AS state"
            " FROM sys.dm_exec_sessions s"
            " LEFT JOIN sys.dm_exec_requests r ON r.session_id = s.session_id"
            " WHERE s.session_id = ? AND r.session_id IS NULL",
            (session_id,),
        )
        if not check:
            raise BackendError(
                f"session {session_id} not found or has an active request; refusing"
            )
        # session_id is validated as an int by the tool layer before this
        # point, so interpolating it into KILL cannot inject SQL.
        if not isinstance(session_id, int):
            raise BackendError("session_id must be an integer")
        with self._pyodbc.connect(self.config.dsn, timeout=10, autocommit=True) as conn:
            conn.execute(f"KILL {session_id}")
        return {"simulated": False, "session": check[0], "terminated": True}


def make_backend(config: Config) -> Backend:
    if config.backend == "postgres":
        return PostgresBackend(config)
    if config.backend == "sqlserver":
        return SqlServerBackend(config)
    return DemoBackend(config)
