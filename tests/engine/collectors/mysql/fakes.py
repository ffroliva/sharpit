"""Fake SQLAlchemy-shaped MySQL connection for unit testing collectors without I/O."""

from __future__ import annotations

import re
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

Row = dict[str, Any]


def kind_of(sql: str) -> str:
    checks = (
        ("@@version", "CAPABILITIES"),
        ("@@server_uuid", "SERVER_ID"),
        ("DATABASE()", "DATABASE"),
        ("SHOW GLOBAL STATUS", "STATUS"),
        ("performance_schema.global_status", "STATUS_PFS"),
        ("SHOW GLOBAL VARIABLES", "VARIABLES"),
        ("@@global.max_connections", "SETTINGS"),
        ("information_schema.innodb_lock_waits", "ROW_LOCKS"),
        ("performance_schema.threads", "SESSIONS"),
        ("performance_schema.setup_consumers", "CONSUMERS"),
        ("performance_schema.setup_instruments", "INSTRUMENTS"),
        ("performance_schema.setup_objects", "OBJECTS"),
        ("performance_schema.table_io_waits_summary_by_index_usage", "INDEX_USAGE"),
        ("performance_schema.table_io_waits_summary_by_table", "TABLE_IO"),
        ("SELECT w.ENGINE, w.REQUESTING_THREAD_ID", "ROW_LOCKS"),
        ("performance_schema.metadata_locks", "METADATA_LOCKS"),
        ("information_schema.innodb_trx", "TRANSACTIONS"),
        ("information_schema.innodb_metrics", "INNODB_METRICS"),
        ("replication_applier_status_by_coordinator", "REPLICATION_COORDINATOR"),
        ("replication_applier_status_by_worker", "REPLICATION_WORKER"),
        ("replication_applier_status", "REPLICATION_APPLIER"),
        ("WHERE SCHEMA_NAME IS NULL AND DIGEST IS NULL", "DIGEST_OVERFLOW"),
        ("information_schema.PROCESSLIST", "SESSIONS"),
        ("events_statements_summary_by_digest", "STATEMENTS"),
        ("information_schema.STATISTICS", "INDEXES"),
        ("information_schema.TABLES", "TABLES"),
        ("sys.innodb_lock_waits", "LOCK_WAITS"),
        ("performance_schema.data_lock_waits", "LOCK_WAITS"),
        ("information_schema.INNODB_LOCK_WAITS", "LOCK_WAITS"),
        ("replication_connection_status", "REPLICATION_RECEIVER"),
        ("SHOW REPLICA STATUS", "REPLICATION"),
        ("SHOW SLAVE STATUS", "REPLICATION"),
    )
    for needle, kind in checks:
        if needle in sql:
            return kind
    return "UNKNOWN"


def default_rows(kind: str) -> list[Row]:
    defaults: dict[str, list[Row]] = {
        "CAPABILITIES": [
            {
                "version": "8.4.0",
                "version_comment": "MySQL Community Server - GPL",
                "performance_schema": 1,
                "account": "app@localhost",
            }
        ],
        "CONSUMERS": [
            {"name": "global_instrumentation", "enabled": "YES"},
            {"name": "statements_digest", "enabled": "YES"},
            {"name": "thread_instrumentation", "enabled": "NO"},
        ],
        "INSTRUMENTS": [
            {"category": "statement", "instruments": 1, "enabled": 1, "timed": 1},
            {"category": "table", "instruments": 1, "enabled": 1, "timed": 1},
            {"category": "metadata-lock", "instruments": 1, "enabled": 1, "timed": 1},
        ],
        "INNODB_METRICS": [
            {"name": "lock_deadlocks", "value": "0", "status": "enabled"},
            {"name": "trx_rseg_history_len", "value": "0", "status": "enabled"},
        ],
        "OBJECTS": [{"schema_name": "app", "object_name": "%", "enabled": "YES", "timed": "YES"}],
        "INDEX_USAGE": [],
        "TABLE_IO": [],
        "ROW_LOCKS": [],
        "METADATA_LOCKS": [],
        "DATABASE": [{"current_database": "app", "connection_id": 999}],
        "STATUS": [
            {"Variable_name": "Threads_connected", "Value": "10"},
            {"Variable_name": "Uptime", "Value": "3600"},
            {"Variable_name": "Queries", "Value": "1000"},
            {"Variable_name": "Slow_queries", "Value": "0"},
            {"Variable_name": "Innodb_buffer_pool_reads", "Value": "5"},
            {"Variable_name": "Innodb_buffer_pool_read_requests", "Value": "95"},
        ],
        "STATUS_PFS": [
            {"name": name, "value": "100" if name == "Uptime" else "0"}
            for name in (
                "Uptime",
                "Threads_connected",
                "Threads_running",
                "Max_used_connections",
                "Connections",
                "Aborted_connects",
                "Innodb_buffer_pool_reads",
                "Innodb_buffer_pool_read_requests",
                "Innodb_buffer_pool_pages_total",
                "Innodb_buffer_pool_pages_data",
                "Innodb_buffer_pool_pages_dirty",
                "Innodb_buffer_pool_pages_free",
                "Innodb_buffer_pool_wait_free",
                "Innodb_row_lock_current_waits",
                "Innodb_row_lock_waits",
                "Innodb_row_lock_time",
                "Innodb_log_waits",
            )
        ],
        "SERVER_ID": [{"server_id": "server-1"}],
        "VARIABLES": [
            {"Variable_name": "max_connections", "Value": "151"},
            {"Variable_name": "version", "Value": "8.4.0"},
            {"Variable_name": "autocommit", "Value": "ON"},
        ],
        "SETTINGS": [
            {"name": name, "value": "1"}
            for name in (
                "max_connections",
                "innodb_buffer_pool_size",
                "innodb_flush_log_at_trx_commit",
                "sync_binlog",
                "log_bin",
                "read_only",
                "super_read_only",
                "transaction_isolation",
                "transaction_read_only",
                "innodb_lock_wait_timeout",
                "performance_schema",
                "performance_schema_digests_size",
                "performance_schema_max_digest_length",
                "max_digest_length",
                "information_schema_stats_expiry",
                "tmp_table_size",
                "sql_mode",
            )
        ],
        "SESSIONS": [
            {
                "thread_id": 101,
                "connection_id": 1,
                "user": "app",
                "host": "localhost",
                "db": "app",
                "command": "Query",
                "state_seconds": 0,
                "state": "executing",
            }
        ],
        "TRANSACTIONS": [
            {
                "connection_id": 1,
                "state": "RUNNING",
                "age_seconds": 1,
                "rows_locked": 0,
                "rows_modified": 0,
            }
        ],
        "STATEMENTS": [
            {
                "schema_name": "app",
                "digest": "abc123",
                "digest_text": "SELECT * FROM users WHERE id = ?",
                "calls": 10,
                "total_time": 10000000000,
                "average_time": 1000000000,
                "max_time": 2000000000,
                "rows_sent": 10,
                "rows_examined": 10,
                "errors": 0,
                "temporary_tables": 0,
                "temporary_disk_tables": 0,
            }
        ],
        "DIGEST_OVERFLOW": [],
        "INDEXES": [
            {
                "table_schema": "app",
                "table_name": "users",
                "index_name": "PRIMARY",
                "non_unique": 0,
                "seq_in_index": 1,
                "column_name": "id",
                "cardinality": 100,
                "index_type": "BTREE",
            }
        ],
        "TABLES": [
            {
                "table_schema": "app",
                "table_name": "users",
                "table_type": "BASE TABLE",
                "engine": "InnoDB",
                "table_rows": 100,
                "avg_row_length": 160,
                "data_length": 16384,
                "index_length": 16384,
                "data_free": 0,
            }
        ],
        "LOCK_WAITS": [],
        "REPLICATION": [],
        "REPLICATION_RECEIVER": [],
        "REPLICATION_APPLIER": [],
        "REPLICATION_COORDINATOR": [],
        "REPLICATION_WORKER": [],
    }
    return defaults.get(kind, [])


class _Result:
    def __init__(self, rows: list[Row]) -> None:
        self._rows = rows

    def scalar(self) -> Any:
        return next(iter(self._rows[0].values())) if self._rows else None

    def mappings(self) -> Iterator[Mapping[str, Any]]:
        yield from self._rows


class _Dialect:
    def __init__(self, name: str = "mysql", version: tuple[int, ...] = (8, 4, 0)) -> None:
        self.name = name
        self.is_async = False
        self.is_mariadb = "mariadb" in name.lower()
        self.server_version_info = version


class FakeMySqlConnection:
    def __init__(self, dialect: str = "mysql", version: tuple[int, ...] = (8, 4, 0)) -> None:
        self.dialect = _Dialect(dialect, version)
        self.rows: dict[str, list[Row]] = {}
        self.failures: dict[str, str] = {}
        self.sql: list[str] = []
        self.parameters: list[tuple[Any, ...]] = []
        self.options: dict[str, Any] = {}
        self.savepoints = 0
        self.rolled_back = 0
        self.invalidated = False
        self.aborted = False

    def with_rows(self, kind: str, *rows: Row) -> FakeMySqlConnection:
        self.rows[kind] = list(rows)
        return self

    def fail(self, kind: str, message: str) -> FakeMySqlConnection:
        self.failures[kind] = message
        return self

    def rollback(self) -> None:
        self.rolled_back += 1
        self.sql.append("ROLLBACK")

    def invalidate(self) -> None:
        self.invalidated = True

    def get_execution_options(self) -> dict[str, Any]:
        return self.options

    def exec_driver_sql(self, sql: str, parameters: tuple[Any, ...] = ()) -> _Result:
        self.sql.append(sql)
        self.parameters.append(parameters)
        if sql.startswith("SET "):
            return _Result([])
        if sql == "SELECT @@version":
            return _Result([{"version": "8.4.0"}])
        if "@@SESSION.autocommit" in sql:
            return _Result([{"autocommit": self.options.get("autocommit", 0)}])
        if "@@SESSION.transaction_read_only" in sql or "@@SESSION.tx_read_only" in sql:
            ro_count = sum(1 for s in self.sql if "transaction_read_only" in s or "tx_read_only" in s)
            return _Result([{"read_only": 0 if ro_count <= 1 else 1}])
        if sql.startswith("SELECT @@SESSION.") and any(
            v in sql for v in ("max_execution_time", "max_statement_time", "innodb_lock_wait_timeout")
        ):
            return _Result([{"timeout": 0}])
        kind = kind_of(sql)
        failure_aliases = {
            "REPLICATION_RECEIVER": "REPLICATION",
            "SETTINGS": "VARIABLES",
        }
        failure_kind = failure_aliases.get(kind, kind) if failure_aliases.get(kind) in self.failures else kind
        if failure_kind in self.failures:
            failure = self.failures[failure_kind]
            raise failure if isinstance(failure, Exception) else RuntimeError(failure)
        _check_shape(sql, mariadb=self.dialect.is_mariadb)
        if kind == "STATUS_PFS":
            rows = self.rows.get(kind, self.rows.get("STATUS", default_rows(kind)))
        elif kind == "REPLICATION_RECEIVER":
            rows = self.rows.get(kind, self.rows.get("REPLICATION", default_rows(kind)))
        elif kind == "SETTINGS":
            rows = self.rows.get(kind, self.rows.get("VARIABLES", default_rows(kind)))
        else:
            rows = self.rows.get(kind, default_rows(kind))
        return _Result(_filter_rows(kind, rows, parameters, _limit_of(sql)))

    @contextmanager
    def begin_nested(self) -> Generator[None]:
        self.savepoints += 1
        try:
            yield
        except BaseException:
            # savepoint rollback
            raise


def _filter_rows(kind: str, rows: list[Row], parameters: tuple[Any, ...], limit: int | None) -> list[Row]:
    if not parameters:
        return rows if limit is None else rows[:limit]
    if kind in ("INDEX_USAGE", "TABLE_IO", "STATEMENTS"):
        column = "table_schema" if kind == "INDEX_USAGE" else "schema_name" if kind == "STATEMENTS" else "object_schema"
        rows = [row for row in rows if row.get(column) == parameters[0]]
    elif kind in ("ROW_LOCKS", "METADATA_LOCKS"):
        if kind == "METADATA_LOCKS" or (rows and "schema_name" in rows[0]):
            rows = [row for row in rows if row.get("schema_name") == parameters[0]]
    elif kind == "TABLES":
        rows = [row for row in rows if row.get("table_schema") == parameters[0]]
    elif kind == "SESSIONS":
        schema, own_connection, _bound_limit = parameters
        rows = [row for row in rows if row.get("db") == schema and str(row.get("connection_id")) != str(own_connection)]
    elif kind == "TRANSACTIONS":
        ids, _bound_limit = parameters
        ids_set = set(ids.split(","))
        rows = [row for row in rows if str(row.get("connection_id")) in ids_set]
    elif kind == "OBJECTS":
        schema = parameters[0]
        rows = [row for row in rows if row.get("schema_name") in (schema, "%")]
        return rows if limit is None else rows[:limit]
    bound_limit = parameters[1] if kind in ("INDEX_USAGE", "TABLE_IO", "STATEMENTS") else parameters[-1]
    return rows[:bound_limit]


class FakeMySqlEngine:
    def __init__(
        self,
        conn: FakeMySqlConnection | None = None,
        refuse: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.conn = conn or FakeMySqlConnection()
        if options:
            self.conn.options.update(options)
        self.dialect = self.conn.dialect
        self.refuse = refuse
        self.connects = 0

    @property
    def options(self) -> dict[str, Any]:
        return self.conn.options

    @options.setter
    def options(self, val: dict[str, Any]) -> None:
        self.conn.options = val

    def get_execution_options(self) -> dict[str, Any]:
        return self.options

    @contextmanager
    def connect(self) -> Generator[FakeMySqlConnection]:
        self.connects += 1
        if self.refuse is not None:
            raise RuntimeError(self.refuse)
        yield self.conn


class FakeRegistry:
    seen_any = True  # EngineRegistry's write-once "an engine was registered"

    def __init__(self, *engines: tuple[str, Any]) -> None:
        self._engines = list(engines)
        self.calls = 0

    def engines(self) -> list[tuple[str, Any]]:
        self.calls += 1
        return list(self._engines)


def _limit_of(sql: str) -> int | None:
    tail = sql.rstrip().rsplit(None, 2)
    if len(tail) == 3 and tail[1].lower() == "limit" and tail[2].isdigit():
        return int(tail[2])
    return None


_SCHEMAS = {"performance_schema", "information_schema", "sys", "mysql", "global"}
_DECLARED = re.compile(r"\b(?:FROM|JOIN)\s+[\w.]+\s+(?:AS\s+)?(\w+)", re.IGNORECASE)
_QUALIFIER = re.compile(r"\b([A-Za-z_]\w*)\.[A-Za-z_]")
# MySQL 8.0 removed information_schema.INNODB_LOCK_WAITS; MariaDB has no performance_schema.data_lock_waits.
_MISSING = {False: "information_schema.INNODB_LOCK_WAITS", True: "performance_schema.data_lock_waits"}


def _check_shape(sql: str, *, mariadb: bool) -> None:
    """Reject what a real server would: an undeclared table alias, or a table this server does not have."""
    declared = {m.lower() for m in _DECLARED.findall(sql)}
    if ") e" in sql:
        declared.add("e")
    unknown = {q for q in _QUALIFIER.findall(sql) if q.lower() not in _SCHEMAS | declared}
    if unknown:
        raise RuntimeError(f"Unknown table '{min(unknown)}'")
    if _MISSING[mariadb].lower() in sql.lower():
        raise RuntimeError(f"Table '{_MISSING[mariadb]}' doesn't exist")
