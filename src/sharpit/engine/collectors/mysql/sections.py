"""The ``mysql`` panel sections and catalog collectors (BootUI 2.2.0 contract §6)."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from sharpit.engine.collectors.mysql.limits import ReadBudget, RowLimits, read_one_past
from sharpit.engine.collectors.mysql.queries import (
    CAPABILITIES_SQL,
    CONSUMERS_SQL,
    CURATED_SETTINGS,
    DATABASE_SQL,
    DIGEST_OVERFLOW_SQL,
    INDEX_USAGE_SQL,
    INSTRUMENTS_SQL,
    LOCK_WAITS_MARIADB_SQL,
    LOCK_WAITS_SQL,
    MAX_OBJECT_RULES,
    OBJECT_RULES_SQL,
    REPLICATION_PFS_SQL,
    SERVER_ID_SQL,
    SESSIONS_FALLBACK_SQL,
    SESSIONS_PFS_SQL,
    SETTINGS_SQL,
    STATEMENTS_COUNT_SQL,
    STATEMENTS_TIMED_SQL,
    STATUS_SHOW_SQL,
    STATUS_SQL,
    TABLES_SQL,
)
from sharpit.engine.collectors.mysql.querytext import mysql_query_text
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, error_text

Dto = dict[str, Any]
Row = dict[str, Any]

# One title per section, for read and skipped sections alike.
SECTIONS = (
    ("sessions", "Active sessions"),
    ("statements", "Top normalized statements"),
    ("indexes", "Index usage and efficiency"),
    ("tables", "Largest tables"),
    ("lock-waits", "Lock waits"),
    ("replication-channels", "Replication channels"),
    ("settings", "Notable configuration"),
)
_TITLES = dict(SECTIONS)
# A collector called without the context's masker still masks (fails closed).
_STRICT = Masker(Exposure.MASKED, True)


@dataclass
class DataSourceData:
    name: str
    database_name: str | None = None
    lower_case_table_names: int | None = None
    server_id: str | None = None
    metrics_started_at: int | None = None
    metrics_observed_at: int | None = None
    capabilities: Dto = field(default_factory=lambda: {})
    sections: list[Dto] = field(default_factory=lambda: [])
    sessions: list[Dto] = field(default_factory=lambda: [])
    statements: list[Dto] = field(default_factory=lambda: [])
    indexes: list[Dto] = field(default_factory=lambda: [])
    tables: list[Dto] = field(default_factory=lambda: [])
    lock_waits: list[Dto] = field(default_factory=lambda: [])
    replication_channels: list[Dto] = field(default_factory=lambda: [])
    metrics: list[Dto] = field(default_factory=lambda: [])
    settings: list[Dto] = field(default_factory=lambda: [])
    diagnostics: list[Dto] = field(default_factory=lambda: [])
    truncated: bool = False
    object_instrumentation: ObjectInstrumentation | None = None


@dataclass(frozen=True)
class _InstrumentationState:
    collection: str
    timing: str


class ObjectInstrumentation:
    """BootUI's exact object, schema wildcard, global wildcard lookup with completeness tracking."""

    def __init__(
        self,
        schema: str | None,
        rows: list[Row] | None,
        truncated: bool = False,
        lower_case_table_names: int | None = None,
    ) -> None:
        self.schema = schema
        self.lower_case_table_names = lower_case_table_names
        self.rules: dict[tuple[str, str], _InstrumentationState] = {}
        self.complete = schema is not None and rows is not None and not truncated
        for row in rows or []:
            rule_schema = row.get("schema_name")
            object_name = row.get("object_name")
            if rule_schema is None or object_name is None:
                self.complete = False
                continue
            key = (str(rule_schema), self._object_name(str(object_name)))
            state = _InstrumentationState(_flag(row.get("enabled")), _flag(row.get("timed")))
            previous = self.rules.get(key)
            if previous is not None and previous != state:
                self.rules[key] = _InstrumentationState("UNKNOWN", "UNKNOWN")
                self.complete = False
            else:
                self.rules[key] = state

    def for_object(self, object_name: str | None) -> tuple[str, str]:
        if self.schema is None or object_name is None:
            return "UNKNOWN", "UNKNOWN"
        exact = self.rules.get((self.schema, self._object_name(object_name)))
        if exact is not None:
            collection = exact.collection
            return collection, _combine(collection, exact.timing)
        if not self.complete:
            return "UNKNOWN", "UNKNOWN"
        schema_rule = self.rules.get((self.schema, "%"))
        state = schema_rule or self.rules.get(("%", "%")) or _InstrumentationState("DISABLED", "DISABLED")
        collection = state.collection
        return collection, _combine(collection, state.timing)

    def _object_name(self, value: str) -> str:
        return value.lower() if self.lower_case_table_names not in (None, 0) else value


def _flag(value: Any) -> str:
    return "ENABLED" if value == "YES" else "DISABLED" if value == "NO" else "UNKNOWN"


def _combine(first: str, second: str) -> str:
    if "DISABLED" in (first, second):
        return "DISABLED"
    return "ENABLED" if first == second == "ENABLED" else "UNKNOWN"


def _diagnostic(source: str, level: str, message: str | None) -> Dto:
    return {"source": source, "level": level, "message": message}


def section_dto(section_id: str, status: str, reason: str | None = None, rows: int = 0, truncated: bool = False) -> Dto:
    return {"id": section_id, "title": _TITLES[section_id], "status": status, "reason": reason, "hint": None,
            "rowCount": rows, "truncated": truncated}  # fmt: skip


def _reason(masker: Masker, exc: Exception) -> str:
    return error_text(masker, exc, Dialect.MYSQL_FAMILY, known=True) or type(exc).__name__


def _rows(conn: Any, sql: str, parameters: tuple[Any, ...] = ()) -> list[Row]:
    with conn.begin_nested():
        result = conn.exec_driver_sql(sql, parameters) if parameters else conn.exec_driver_sql(sql)
        return [dict(r) for r in result.mappings()]


def _read_section(
    conn: Any,
    masker: Masker,
    data: DataSourceData,
    section_id: str,
    sql: str,
    limit: int,
    build: Callable[[list[Row]], list[Dto]],
) -> Dto:
    """Run one section's query; a failure is ``FAILED`` with the masked driver error, never an empty success."""
    try:
        retained, truncated = read_one_past(build(_rows(conn, sql)), limit)
    except Exception as exc:  # noqa: BLE001 - every driver error becomes the section's reason
        return section_dto(section_id, "FAILED", _reason(masker, exc))
    setattr(data, section_id.replace("-", "_"), retained)
    data.truncated = data.truncated or truncated
    return section_dto(section_id, "AVAILABLE", rows=len(retained), truncated=truncated)


def _bounded(sql: str, limit: int) -> str:
    return f"{sql.strip()} LIMIT {limit + 1}"


def collect_capabilities(conn: Any, data: DataSourceData) -> Dto:
    """Probe source and instrumentation states without changing Performance Schema configuration."""
    version = ""
    version_comment = ""
    pfs_raw: Any = None
    pfs_readability = "UNKNOWN"
    try:
        cap_rows = list(conn.exec_driver_sql(CAPABILITIES_SQL).mappings())
        row: dict[str, Any] = dict(cap_rows[0]) if cap_rows else {}
        version = str(row.get("version") or "")
        version_comment = str(row.get("version_comment") or "")
        pfs_raw = row.get("performance_schema")
        data.lower_case_table_names = _integer(row.get("lower_case_table_names"))
        pfs_readability = "READABLE" if pfs_raw is not None else "UNKNOWN"
    except Exception as exc:
        # Fallback to individual selects if composite select fails
        with contextlib.suppress(Exception):
            version = str(conn.exec_driver_sql("SELECT @@version").scalar() or "")
        with contextlib.suppress(Exception):
            version_comment = str(conn.exec_driver_sql("SELECT @@version_comment").scalar() or "")
        try:
            pfs_raw = conn.exec_driver_sql("SELECT @@performance_schema").scalar()
            pfs_readability = "READABLE" if pfs_raw is not None else "UNKNOWN"
        except Exception as pfs_exc:
            pfs_readability = _readability(pfs_exc)
        if pfs_readability == "UNKNOWN":
            pfs_readability = _readability(exc)

    dialect = getattr(conn, "dialect", None)
    is_mariadb = (
        getattr(dialect, "is_mariadb", False)
        or "mariadb" in str(getattr(dialect, "name", "")).lower()
        or "-mariadb" in version.lower()
        or "mariadb" in version_comment.lower()
    )

    pfs_enabled = None if pfs_raw is None else str(pfs_raw).strip().lower() in ("1", "on", "true") or pfs_raw == 1

    caps: Dto = {
        "serverVersion": version,
        "serverComment": version_comment,
        "isMariaDb": is_mariadb,
        "performanceSchema": pfs_enabled,
        "sourceStates": {
            "performance-schema": {
                "readability": pfs_readability,
                "collection": "ENABLED" if pfs_enabled is True else "DISABLED" if pfs_enabled is False else "UNKNOWN",
                "timing": "NOT_APPLICABLE",
            }
        },
    }
    data.capabilities = caps

    if pfs_enabled is False:
        msg = (
            "performance_schema is disabled on this server. Statements and performance statistics "
            "require performance_schema."
        )
        data.diagnostics.append(_diagnostic(f"{data.name}/capabilities", "WARNING", msg))

    try:
        db_rows = list(conn.exec_driver_sql(DATABASE_SQL).mappings())
        db_row: dict[str, Any] = dict(db_rows[0]) if db_rows else {}
        data.database_name = cast("str | None", db_row.get("current_database"))
    except Exception:
        data.database_name = None
    if not is_mariadb:
        with contextlib.suppress(Exception):
            data.server_id = str(conn.exec_driver_sql(SERVER_ID_SQL).scalar() or "") or None

    source_states = caps["sourceStates"]
    if pfs_enabled is False:
        for source in ("statement-digest", "table-io", "metadata-locks", "object-rules"):
            source_states[source] = {
                "readability": "NOT_APPLICABLE",
                "collection": "DISABLED" if source != "object-rules" else "NOT_APPLICABLE",
                "timing": "NOT_APPLICABLE",
                "completeness": "NOT_APPLICABLE" if source == "object-rules" else None,
            }
        data.object_instrumentation = ObjectInstrumentation(
            data.database_name, None, lower_case_table_names=data.lower_case_table_names
        )
        return caps

    consumers: dict[str, str] = {}
    consumers_readability = "UNKNOWN"
    try:
        consumer_rows = _rows(conn, CONSUMERS_SQL)
        consumers = {str(r["name"]): str(r["enabled"]) for r in consumer_rows if r.get("name") is not None}
        consumers_readability = "READABLE"
    except Exception as exc:  # noqa: BLE001 - preserve denied versus unread capability evidence
        consumers_readability = _readability(exc)

    global_instrumentation = _flag(consumers.get("global_instrumentation"))
    digest_consumer = _flag(consumers.get("statements_digest"))
    statement_collection = _combine(global_instrumentation, digest_consumer)
    if consumers_readability == "DENIED":
        statement_collection = "UNKNOWN"
    statement_readability = consumers_readability if consumers_readability != "READABLE" else "READABLE"

    instrument_rows: list[Row] = []
    instrument_readability = "UNKNOWN"
    try:
        instrument_rows = _rows(conn, INSTRUMENTS_SQL)
        instrument_readability = "READABLE"
    except Exception as exc:  # noqa: BLE001 - preserve denied versus unread capability evidence
        instrument_readability = _readability(exc)
    instrument_by_category = {str(r.get("category")): r for r in instrument_rows}

    def aggregate(category: str, collection_parent: str = "ENABLED") -> tuple[str, str]:
        row = instrument_by_category.get(category)
        if row is None:
            return "UNKNOWN", "UNKNOWN"
        collection = _instrument_state(row, "enabled")
        timing = _instrument_state(row, "timed")
        if category == "statement" and collection != "ENABLED":
            collection = "UNKNOWN"
        collection = _combine(collection_parent, collection)
        return collection, _combine(collection, timing)

    statement_timing_collection, statement_timing = aggregate("statement")
    if consumers_readability == "DENIED" or instrument_readability == "DENIED":
        statement_timing_collection = "UNKNOWN"
        statement_timing = "UNKNOWN"
    source_states["statement-digest"] = {
        "readability": statement_readability if instrument_readability == "READABLE" else instrument_readability,
        "collection": _combine(statement_collection, statement_timing_collection),
        "timing": statement_timing,
    }
    table_collection, table_timing = aggregate("table", global_instrumentation)
    if instrument_readability == "DENIED" or consumers_readability == "DENIED":
        table_collection = "UNKNOWN"
        table_timing = "UNKNOWN"
    source_states["table-io"] = {
        "readability": instrument_readability if consumers_readability == "READABLE" else consumers_readability,
        "collection": table_collection,
        "timing": table_timing,
    }
    metadata_collection, metadata_timing = aggregate("metadata-lock", global_instrumentation)
    if instrument_readability == "DENIED" or consumers_readability == "DENIED":
        metadata_collection = "UNKNOWN"
        metadata_timing = "UNKNOWN"
    source_states["metadata-locks"] = {
        "readability": instrument_readability if consumers_readability == "READABLE" else consumers_readability,
        "collection": metadata_collection,
        "timing": metadata_timing,
    }
    object_rows: list[Row] | None = None
    object_truncated = False
    object_readability = "UNKNOWN"
    if data.database_name is not None:
        try:
            raw_rules = _rows(conn, OBJECT_RULES_SQL, (data.database_name,))
            object_rows, object_truncated = read_one_past(raw_rules, MAX_OBJECT_RULES)
            object_readability = "READABLE"
        except Exception as exc:  # noqa: BLE001 - object-rule denial leaves per-object state unknown
            object_readability = _readability(exc)
    data.object_instrumentation = ObjectInstrumentation(
        data.database_name, object_rows, object_truncated, data.lower_case_table_names
    )
    source_states["object-rules"] = {
        "readability": object_readability,
        "collection": "NOT_APPLICABLE",
        "timing": "NOT_APPLICABLE",
        "completeness": "COMPLETE" if data.object_instrumentation.complete else "UNKNOWN",
    }

    return caps


def _readability(exc: Exception) -> str:
    message = str(exc).lower()
    return "DENIED" if "access denied" in message or "permission denied" in message else "UNKNOWN"


def _instrument_state(row: Row, column: str) -> str:
    count = row.get(column)
    instruments = row.get("instruments")
    if count == 0 or count == "0":
        return "DISABLED"
    if count is not None and instruments is not None and str(count) == str(instruments):
        return "ENABLED"
    return "UNKNOWN"


def _integer(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def collect_sessions(conn: Any, masker: Masker, limits: RowLimits, data: DataSourceData) -> Dto:
    sql = SESSIONS_PFS_SQL if data.capabilities.get("performanceSchema", True) else SESSIONS_FALLBACK_SQL

    def build(rows: list[Row]) -> list[Dto]:
        return [
            {
                "id": r.get("id"),
                "user": r.get("user"),
                "host": r.get("host"),
                "db": r.get("db"),
                "command": r.get("command"),
                "time": r.get("time"),
                "state": r.get("state"),
                "info": mysql_query_text(masker, r.get("info")),
                "currentStatement": mysql_query_text(masker, r.get("current_statement")),
            }
            for r in rows
        ]

    return _read_section(conn, masker, data, "sessions", _bounded(sql, limits.max_sessions), limits.max_sessions,
                         build)  # fmt: skip


def collect_statements(conn: Any, masker: Masker, limits: RowLimits, data: DataSourceData) -> Dto:
    if data.database_name is None:
        return section_dto("statements", "SKIPPED", "No selected schema is available for statement digests.")
    if data.capabilities.get("performanceSchema") is not True:
        return section_dto("statements", "SKIPPED", "Performance Schema availability is unknown or disabled.")
    state = data.capabilities.get("sourceStates", {}).get("statement-digest", {})
    collection = state.get("collection", "UNKNOWN")
    if collection == "DISABLED":
        reason = "Statement digest collection is disabled; no empty-workload conclusion is possible."
        return section_dto("statements", "SKIPPED", reason)
    timed = state.get("timing") == "ENABLED"
    limit = limits.max_statements
    sql = STATEMENTS_TIMED_SQL if timed else STATEMENTS_COUNT_SQL
    try:
        rows = _rows(conn, sql, (data.database_name, limit + 1))
        retained, truncated = read_one_past(rows, limit)
    except Exception as exc:  # noqa: BLE001 - driver errors become the section's masked reason
        return section_dto("statements", "FAILED", _reason(masker, exc))

    for row in retained:
        data.statements.append(
            {
                "digest": row.get("digest"),
                "schema": row.get("schema_name"),
                "digestText": mysql_query_text(masker, row.get("digest_text")),
                "calls": _counter(row.get("calls")),
                "totalTimeMs": _milliseconds(row.get("total_time"), timed),
                "averageTimeMs": _milliseconds(row.get("average_time"), timed),
                "maxTimeMs": _milliseconds(row.get("max_time"), timed),
                "rowsExamined": _counter(row.get("rows_examined")),
                "rowsSent": _counter(row.get("rows_sent")),
                "errors": _counter(row.get("errors")),
                "temporaryTables": _counter(row.get("temporary_tables")),
                "temporaryDiskTables": _counter(row.get("temporary_disk_tables")),
            }
        )
    data.truncated = data.truncated or truncated
    reasons: list[str] = []
    if collection != "ENABLED" or not timed:
        reasons.append(
            "Digest collection or timing coverage is incomplete or unknown. Unknown timing is not zero; "
            "ranking uses call count when timing is unavailable."
        )
    try:
        overflow_rows = _rows(conn, DIGEST_OVERFLOW_SQL)
        overflow_calls = _counter(overflow_rows[0].get("calls")) if overflow_rows else None
        overflow_state = {
            "readability": "READABLE",
            "collection": "ENABLED" if not overflow_rows or overflow_calls is not None else "UNKNOWN",
            "timing": "NOT_APPLICABLE",
            "scope": "SERVER",
        }
        if overflow_calls is not None and int(overflow_calls) > 0:
            reasons.append(
                "MySQL's server-wide null-digest overflow bucket contains calls. "
                "These cannot be attributed to this schema and are separate from BootUI row caps."
            )
    except Exception as exc:  # noqa: BLE001 - the section survives an independent overflow probe failure
        overflow_state = {
            "readability": _readability(exc),
            "collection": "UNKNOWN",
            "timing": "NOT_APPLICABLE",
            "scope": "SERVER",
        }
        reasons.append(f"Server-wide digest overflow could not be read: {_reason(masker, exc)}")
    data.capabilities.setdefault("sourceStates", {})["digest-overflow"] = overflow_state
    return section_dto("statements", "AVAILABLE", " ".join(reasons) or None, len(retained), truncated)


def collect_indexes(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    if data.database_name is None:
        return section_dto("indexes", "SKIPPED", "No selected schema is available for index I/O statistics.")
    if data.capabilities.get("performanceSchema") is not True:
        return section_dto("indexes", "SKIPPED", "Performance Schema availability is unknown or disabled.")
    limit = limits.max_indexes
    try:
        rows = _rows(conn, INDEX_USAGE_SQL, (data.database_name, limit + 1))
        retained, truncated = read_one_past(rows, limit)
    except Exception as exc:  # noqa: BLE001 - driver errors become the section's masked reason
        return section_dto("indexes", "FAILED", _reason(masker, exc))

    state = data.capabilities.get("sourceStates", {}).get("table-io", {})
    global_collection = state.get("collection", "UNKNOWN")
    global_timing = state.get("timing", "UNKNOWN")
    for row in retained:
        local_collection, local_timing = (
            data.object_instrumentation.for_object(row.get("table_name"))
            if data.object_instrumentation is not None
            else ("UNKNOWN", "UNKNOWN")
        )
        collection = _combine(global_collection, local_collection)
        timing = _combine(global_timing, local_timing)
        collected = collection == "ENABLED"
        data.indexes.append(
            {
                "tableSchema": row.get("table_schema"),
                "tableName": row.get("table_name"),
                "indexName": row.get("index_name"),
                "readOperations": _counter(row.get("read_ops")) if collected else None,
                "writeOperations": _counter(row.get("write_ops")) if collected else None,
                "fetchOperations": _counter(row.get("fetches")) if collected else None,
                "insertOperations": _counter(row.get("inserts")) if collected else None,
                "updateOperations": _counter(row.get("updates")) if collected else None,
                "deleteOperations": _counter(row.get("deletes")) if collected else None,
                "totalTimeMs": _milliseconds(row.get("time"), timing == "ENABLED"),
            }
        )
    data.truncated = data.truncated or truncated
    reason = None
    if global_collection != "ENABLED":
        reason = "Table I/O collection is disabled or unknown; affected operation counts are withheld."
    elif global_timing != "ENABLED":
        reason = "Table I/O timing is disabled or unknown; affected durations are withheld."
    if data.object_instrumentation is not None and not data.object_instrumentation.complete:
        rule_reason = "Object instrumentation rules are unread or truncated; unmatched object evidence is unknown."
        reason = f"{reason} {rule_reason}" if reason is not None else rule_reason
    return section_dto("indexes", "AVAILABLE", reason, rows=len(retained), truncated=truncated)


def _counter(value: Any) -> str | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return str(parsed) if parsed >= 0 else None


def _milliseconds(value: Any, timed: bool) -> float | None:
    if not timed:
        return None
    try:
        parsed = Decimal(str(value)) / Decimal(1_000_000_000)
    except (InvalidOperation, TypeError, ValueError):
        return None
    try:
        result = float(parsed)
    except OverflowError:
        return None
    return result if parsed.is_finite() and parsed >= 0 and result < float("inf") else None


def collect_tables(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    def build(rows: list[Row]) -> list[Dto]:
        return [
            {
                "tableSchema": r.get("table_schema"),
                "tableName": r.get("table_name"),
                "tableType": r.get("table_type"),
                "engine": r.get("engine"),
                "tableRows": r.get("table_rows"),
                "avgRowLength": r.get("avg_row_length"),
                "dataLength": r.get("data_length"),
                "indexLength": r.get("index_length"),
                "dataFree": r.get("data_free"),
            }
            for r in rows
        ]

    limit = limits.max_tables
    return _read_section(conn, masker, data, "tables", _bounded(TABLES_SQL, limit), limit, build)


def collect_lock_waits(conn: Any, masker: Masker, limits: RowLimits, data: DataSourceData) -> Dto:
    sql = LOCK_WAITS_MARIADB_SQL if data.capabilities.get("isMariaDb") else LOCK_WAITS_SQL

    def build(rows: list[Row]) -> list[Dto]:
        return [
            {
                "waitingTrxId": r.get("waiting_trx_id"),
                "waitingPid": r.get("waiting_pid"),
                "waitingQuery": mysql_query_text(masker, r.get("waiting_query")),
                "blockingTrxId": r.get("blocking_trx_id"),
                "blockingPid": r.get("blocking_pid"),
                "blockingQuery": mysql_query_text(masker, r.get("blocking_query")),
            }
            for r in rows
        ]

    limit = limits.max_lock_waits
    return _read_section(conn, masker, data, "lock-waits", _bounded(sql, limit), limit, build)


def collect_replication(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    if data.capabilities.get("isMariaDb"):
        return section_dto(
            "replication-channels", "SKIPPED", "MariaDB has no performance_schema.replication_connection_status."
        )

    def build(rows: list[Row]) -> list[Dto]:
        return [
            {
                "channelName": r.get("channel_name"),
                "serviceState": r.get("service_state"),
                "sourceUuid": r.get("source_uuid"),
                "lastErrorNumber": r.get("last_error_number"),
                "lastErrorMessage": (
                    None
                    if (message := r.get("last_error_message")) is None
                    else error_text(masker, message, dialect=Dialect.MYSQL_FAMILY, known=True)
                ),
                "lastErrorTimestamp": r.get("last_error_timestamp"),
            }
            for r in rows
        ]

    limit = limits.max_replication_channels
    return _read_section(conn, masker, data, "replication-channels", _bounded(REPLICATION_PFS_SQL, limit), limit,
                         build)  # fmt: skip


def collect_settings(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    def build(rows: list[Row]) -> list[Dto]:
        found = {
            str(r["Variable_name"]).lower(): str(r["Value"]) for r in rows if "Variable_name" in r and "Value" in r
        }
        return [
            {"name": name, "value": found[name.lower()], "scope": "GLOBAL", "source": "SERVER"}
            for name in sorted(CURATED_SETTINGS)
            if name.lower() in found
        ]

    return _read_section(conn, masker, data, "settings", SETTINGS_SQL, limits.max_settings, build)


_METRIC_LABELS = {
    "Uptime": "Server uptime",
    "Threads_connected": "Connected clients",
    "Threads_running": "Non-sleeping threads",
    "Max_used_connections": "Peak simultaneous connections",
    "Connections": "Connection attempts",
    "Aborted_connects": "Failed connection attempts",
    "Innodb_buffer_pool_reads": "Buffer-pool disk reads",
    "Innodb_buffer_pool_read_requests": "Buffer-pool logical read requests",
    "Innodb_buffer_pool_pages_total": "Total buffer-pool pages",
    "Innodb_buffer_pool_pages_data": "Buffer-pool data pages",
    "Innodb_buffer_pool_pages_dirty": "Dirty buffer-pool pages",
    "Innodb_buffer_pool_pages_free": "Free buffer-pool pages",
    "Innodb_buffer_pool_wait_free": "Buffer-pool free-page waits",
    "Innodb_row_lock_current_waits": "Current row-lock waits",
    "Innodb_row_lock_waits": "Cumulative row-lock waits",
    "Innodb_row_lock_time": "Cumulative row-lock wait time",
    "Innodb_log_waits": "Redo log buffer waits",
}


def _metric(metric_id: str, value: str | None) -> Dto:
    unit = (
        "seconds"
        if metric_id == "Uptime"
        else "milliseconds"
        if metric_id == "Innodb_row_lock_time"
        else "pages"
        if "pages_" in metric_id.lower()
        else "count"
    )
    return {
        "id": metric_id,
        "label": _METRIC_LABELS[metric_id],
        "value": value,
        "unit": unit,
        "scope": "SERVER",
        "source": "global_status",
    }


def collect_metrics(conn: Any, data: DataSourceData, masker: Masker = _STRICT) -> list[Dto]:
    """Read BootUI's fixed status inventory and preserve exact unsigned counter values."""
    started_at = time.time_ns() // 1_000_000
    rows: list[Row]
    try:
        if data.capabilities.get("performanceSchema") is False:
            rows = _rows(conn, STATUS_SHOW_SQL)
        else:
            rows = _rows(conn, STATUS_SQL)
    except Exception as pfs_exc:  # noqa: BLE001 - SHOW is the bounded BootUI fallback
        try:
            rows = _rows(conn, STATUS_SHOW_SQL)
        except Exception as exc:  # noqa: BLE001 - both independent status reads failed
            data.diagnostics.append(_diagnostic(f"{data.name}/metrics", "ERROR", _reason(masker, exc)))
            return []
        data.diagnostics.append(_diagnostic(f"{data.name}/metrics", "INFO", _reason(masker, pfs_exc)))
    data.metrics_started_at = started_at
    data.metrics_observed_at = time.time_ns() // 1_000_000
    status = {
        str(r.get("name", r.get("Variable_name"))): r.get("value", r.get("Value"))
        for r in rows
        if r.get("name", r.get("Variable_name")) is not None
    }
    metrics = [_metric(name, _counter(status[name])) for name in _METRIC_LABELS if name in status]
    if len(status) != len(_METRIC_LABELS):
        data.diagnostics.append(
            _diagnostic(
                f"{data.name}/metrics",
                "WARNING",
                "Some requested server status variables are absent; absent does not mean zero.",
            )
        )
    data.metrics = metrics
    return metrics


BUDGET_SKIPPED = "The read budget ran out before this section was read."


def collect_all(
    conn: Any,
    masker: Masker,
    limits: RowLimits,
    budget: ReadBudget,
    data: DataSourceData,
) -> DataSourceData:
    collect_capabilities(conn, data)
    collect_metrics(conn, data, masker)

    collectors: dict[str, Callable[[], Dto]] = {
        "sessions": lambda: collect_sessions(conn, masker, limits, data),
        "statements": lambda: collect_statements(conn, masker, limits, data),
        "indexes": lambda: collect_indexes(conn, limits, data, masker),
        "tables": lambda: collect_tables(conn, limits, data, masker),
        "lock-waits": lambda: collect_lock_waits(conn, masker, limits, data),
        "replication-channels": lambda: collect_replication(conn, limits, data, masker),
        "settings": lambda: collect_settings(conn, limits, data, masker),
    }
    for section_id, _title in SECTIONS:
        exhausted = budget.exhausted()
        data.sections.append(
            section_dto(section_id, "SKIPPED", BUDGET_SKIPPED) if exhausted else collectors[section_id]()
        )
    return data
