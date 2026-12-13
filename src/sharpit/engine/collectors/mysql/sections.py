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
    INNODB_METRICS_MARIADB_SQL,
    INNODB_METRICS_SQL,
    INSTRUMENTS_SQL,
    MAX_OBJECT_RULES,
    METADATA_LOCKS_SQL,
    OBJECT_RULES_SQL,
    REPLICATION_APPLIER_SQL,
    REPLICATION_COORDINATOR_SQL,
    REPLICATION_RECEIVER_SQL,
    REPLICATION_WORKER_SQL,
    ROW_LOCK_WAITS_MARIADB_EXACT_SQL,
    ROW_LOCK_WAITS_MARIADB_SQL,
    ROW_LOCK_WAITS_SQL,
    SERVER_ID_SQL,
    SESSIONS_SQL,
    SETTINGS_SQL,
    STATEMENTS_COUNT_SQL,
    STATEMENTS_TIMED_SQL,
    STATUS_SHOW_SQL,
    STATUS_SQL,
    TABLE_IO_EXACT_SQL,
    TABLE_IO_FOLDED_SQL,
    TABLES_EXACT_SQL,
    TABLES_FOLDED_SQL,
    TRANSACTIONS_SQL,
)
from sharpit.engine.collectors.mysql.querytext import mysql_query_text
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, error_text

Dto = dict[str, Any]
Row = dict[str, Any]

# One title per section, for read and skipped sections alike.
SECTIONS = (
    ("vital-signs", "Vital signs"),
    ("sessions", "Active sessions"),
    ("statements", "Top normalized statements"),
    ("indexes", "Index usage and efficiency"),
    ("tables", "Largest tables"),
    ("innodb", "InnoDB"),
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
    connection_id: str | None = None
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
    innodb: list[Dto] = field(default_factory=lambda: [])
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
    version, comment, raw_pfs, pfs_readability = _probe_identity(conn, data)
    is_mariadb = _is_mariadb(conn, version, comment)
    pfs_enabled = _performance_schema_state(raw_pfs)
    source_states = {
        "performance-schema": {
            "readability": pfs_readability,
            "collection": _enabled_state(pfs_enabled),
            "timing": "NOT_APPLICABLE",
        }
    }
    data.capabilities = {
        "serverVersion": version,
        "serverComment": comment,
        "isMariaDb": is_mariadb,
        "performanceSchema": pfs_enabled,
        "sourceStates": source_states,
    }
    _read_connection_identity(conn, data, is_mariadb)
    if pfs_enabled is False:
        _disabled_source_states(data, source_states)
    else:
        source_states.update(_instrumentation_states(conn, data))
    return data.capabilities


def _probe_identity(conn: Any, data: DataSourceData) -> tuple[str, str, Any, str]:
    version = ""
    comment = ""
    raw_pfs: Any = None
    readability = "UNKNOWN"
    try:
        rows = list(conn.exec_driver_sql(CAPABILITIES_SQL).mappings())
        row: dict[str, Any] = dict(rows[0]) if rows else {}
        version = str(row.get("version") or "")
        comment = str(row.get("version_comment") or "")
        raw_pfs = row.get("performance_schema")
        data.lower_case_table_names = _integer(row.get("lower_case_table_names"))
        readability = "READABLE" if raw_pfs is not None else "UNKNOWN"
    except Exception as exc:
        with contextlib.suppress(Exception):
            version = str(conn.exec_driver_sql("SELECT @@version").scalar() or "")
        with contextlib.suppress(Exception):
            comment = str(conn.exec_driver_sql("SELECT @@version_comment").scalar() or "")
        try:
            raw_pfs = conn.exec_driver_sql("SELECT @@performance_schema").scalar()
            readability = "READABLE" if raw_pfs is not None else "UNKNOWN"
        except Exception as pfs_exc:
            readability = _readability(pfs_exc)
        if readability == "UNKNOWN":
            readability = _readability(exc)
    return version, comment, raw_pfs, readability


def _is_mariadb(conn: Any, version: str, comment: str) -> bool:
    dialect = getattr(conn, "dialect", None)
    return (
        getattr(dialect, "is_mariadb", False)
        or "mariadb" in str(getattr(dialect, "name", "")).lower()
        or "-mariadb" in version.lower()
        or "mariadb" in comment.lower()
    )


def _performance_schema_state(raw: Any) -> bool | None:
    return None if raw is None else str(raw).strip().lower() in ("1", "on", "true") or raw == 1


def _enabled_state(enabled: bool | None) -> str:
    return "ENABLED" if enabled is True else "DISABLED" if enabled is False else "UNKNOWN"


def _read_connection_identity(conn: Any, data: DataSourceData, is_mariadb: bool) -> None:
    try:
        rows = list(conn.exec_driver_sql(DATABASE_SQL).mappings())
        row: dict[str, Any] = dict(rows[0]) if rows else {}
        data.database_name = cast("str | None", row.get("current_database"))
        data.connection_id = _counter(row.get("connection_id"))
    except Exception:
        data.database_name = None
    if not is_mariadb:
        with contextlib.suppress(Exception):
            data.server_id = str(conn.exec_driver_sql(SERVER_ID_SQL).scalar() or "") or None


def _disabled_source_states(data: DataSourceData, states: Dto) -> None:
    message = (
        "performance_schema is disabled on this server. Statements and performance statistics "
        "require performance_schema."
    )
    data.diagnostics.append(_diagnostic(f"{data.name}/capabilities", "WARNING", message))
    for source in ("statement-digest", "table-io", "metadata-locks", "object-rules"):
        states[source] = {
            "readability": "NOT_APPLICABLE",
            "collection": "DISABLED" if source != "object-rules" else "NOT_APPLICABLE",
            "timing": "NOT_APPLICABLE",
            "completeness": "NOT_APPLICABLE" if source == "object-rules" else None,
        }
    data.object_instrumentation = ObjectInstrumentation(
        data.database_name, None, lower_case_table_names=data.lower_case_table_names
    )


def _read_capability_rows(conn: Any, sql: str, parameters: tuple[Any, ...] = ()) -> tuple[list[Row], str]:
    try:
        return _rows(conn, sql, parameters), "READABLE"
    except Exception as exc:  # noqa: BLE001 - preserve denied and unread evidence states
        return [], _readability(exc)


def _instrument_source_state(
    rows: dict[str, Row], category: str, parent: str = "ENABLED", statement: bool = False
) -> tuple[str, str]:
    row = rows.get(category)
    if row is None:
        return "UNKNOWN", "UNKNOWN"
    collection = _instrument_state(row, "enabled")
    timing = _instrument_state(row, "timed")
    if statement and collection != "ENABLED":
        collection = "UNKNOWN"
    collection = _combine(parent, collection)
    return collection, _combine(collection, timing)


def _source_readability(consumers: str, instruments: str) -> str:
    return consumers if instruments == "READABLE" else instruments


def _instrumentation_states(conn: Any, data: DataSourceData) -> Dto:
    consumers, consumers_readability = _read_capability_rows(conn, CONSUMERS_SQL)
    consumer_values = {str(row["name"]): str(row["enabled"]) for row in consumers if row.get("name") is not None}
    global_state = _flag(consumer_values.get("global_instrumentation"))
    digest_state = _combine(global_state, _flag(consumer_values.get("statements_digest")))
    instruments, instrument_readability = _read_capability_rows(conn, INSTRUMENTS_SQL)
    by_category = {str(row.get("category")): row for row in instruments}

    statement_collection, statement_timing = _instrument_source_state(by_category, "statement", statement=True)
    if "DENIED" in (consumers_readability, instrument_readability):
        statement_collection = statement_timing = "UNKNOWN"
    table_state = _instrument_source_state(by_category, "table", global_state)
    metadata_state = _instrument_source_state(by_category, "metadata-lock", global_state)
    if "DENIED" in (consumers_readability, instrument_readability):
        table_state = metadata_state = ("UNKNOWN", "UNKNOWN")
    object_state, data.object_instrumentation = _object_rule_state(conn, data)
    return {
        "statement-digest": {
            "readability": _source_readability(consumers_readability, instrument_readability),
            "collection": _combine(digest_state, statement_collection),
            "timing": statement_timing,
        },
        "table-io": {
            "readability": _source_readability(consumers_readability, instrument_readability),
            "collection": table_state[0],
            "timing": table_state[1],
        },
        "metadata-locks": {
            "readability": _source_readability(consumers_readability, instrument_readability),
            "collection": metadata_state[0],
            "timing": metadata_state[1],
        },
        "object-rules": object_state,
    }


def _object_rule_state(conn: Any, data: DataSourceData) -> tuple[Dto, ObjectInstrumentation]:
    rows: list[Row] | None = None
    truncated = False
    readability = "UNKNOWN"
    if data.database_name is not None:
        found, readability = _read_capability_rows(conn, OBJECT_RULES_SQL, (data.database_name,))
        if readability == "READABLE":
            rows, truncated = read_one_past(found, MAX_OBJECT_RULES)
    instrumentation = ObjectInstrumentation(data.database_name, rows, truncated, data.lower_case_table_names)
    return (
        {
            "readability": readability,
            "collection": "NOT_APPLICABLE",
            "timing": "NOT_APPLICABLE",
            "completeness": "COMPLETE" if instrumentation.complete else "UNKNOWN",
        },
        instrumentation,
    )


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
    if data.database_name is None:
        return section_dto("sessions", "SKIPPED", "No selected schema is available for session association.")
    if data.connection_id is None:
        return section_dto("sessions", "SKIPPED", "The current connection ID is unavailable for self-exclusion.")
    if data.capabilities.get("performanceSchema") is not True:
        return section_dto("sessions", "SKIPPED", "Performance Schema availability is unknown or disabled.")
    limit = limits.max_sessions
    try:
        rows = _rows(conn, SESSIONS_SQL, (data.database_name, data.connection_id, limit + 1))
        retained, truncated = read_one_past(rows, limit)
    except Exception as exc:  # noqa: BLE001 - driver errors become the section's masked reason
        return section_dto("sessions", "FAILED", _reason(masker, exc))

    connection_ids = [_counter(row.get("connection_id")) for row in retained]
    valid_ids = [connection_id for connection_id in connection_ids if connection_id is not None]
    transactions: dict[str, Row] = {}
    reasons: list[str] = []
    if len(valid_ids) != len(retained):
        reasons.append("Some retained session IDs are unreadable; associated transaction facts are unknown.")
    if valid_ids:
        try:
            tx_rows = _rows(conn, TRANSACTIONS_SQL, (",".join(valid_ids), limit + 1))
            transactions = {
                connection_id: row
                for row in tx_rows
                if (connection_id := _counter(row.get("connection_id"))) is not None
            }
            data.capabilities.setdefault("sourceStates", {})["innodb-transactions"] = {
                "readability": "READABLE",
                "collection": "ENABLED",
                "timing": "NOT_APPLICABLE",
                "scope": "SELECTED_SCHEMA",
            }
            if any(connection_id not in transactions for connection_id in valid_ids):
                reasons.append(
                    "Some session transaction facts did not match a readable transaction row; values are unknown."
                )
        except Exception as exc:  # noqa: BLE001 - preserve session rows when transaction details are denied
            data.capabilities.setdefault("sourceStates", {})["innodb-transactions"] = {
                "readability": _readability(exc),
                "collection": "UNKNOWN",
                "timing": "NOT_APPLICABLE",
                "scope": "SELECTED_SCHEMA",
            }
            reasons.append(f"Transaction facts could not be read: {_reason(masker, exc)}")

    for row in retained:
        connection_id = _counter(row.get("connection_id"))
        transaction = transactions.get(connection_id or "", {})
        data.sessions.append(
            {
                "threadId": _counter(row.get("thread_id")),
                "connectionId": connection_id,
                "user": _masked_value(masker, "mysql.user", row.get("user")),
                "host": _masked_value(masker, "mysql.host", row.get("host")),
                "database": _mask_text(masker, row.get("db")),
                "command": _mask_text(masker, row.get("command")),
                "state": _mask_text(masker, row.get("state")),
                "stateSeconds": _number(row.get("state_seconds")),
                "transactionState": _mask_text(masker, transaction.get("state")),
                "transactionAgeSeconds": _number(transaction.get("age_seconds")),
                "rowsLocked": _counter(transaction.get("rows_locked")),
                "rowsModified": _counter(transaction.get("rows_modified")),
            }
        )
    data.truncated = data.truncated or truncated
    return section_dto("sessions", "AVAILABLE", " ".join(reasons) or None, len(retained), truncated)


def _masked_value(masker: Masker, key: str, value: Any) -> str | None:
    if value is None:
        return None
    shown, _masked = masker.mask(key, value)
    return _mask_text(masker, shown)


def _mask_text(masker: Masker, value: Any) -> str | None:
    return masker.mask_text(str(value)) if value is not None else None


def _number(value: Any) -> float | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite() or number < 0:
        return None
    try:
        result = float(number)
    except OverflowError:
        return None
    return result if result < float("inf") else None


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
    if data.database_name is None:
        return section_dto("tables", "SKIPPED", "No selected schema is available for table I/O statistics.")

    limit = limits.max_tables
    folded = data.lower_case_table_names not in (None, 0)
    catalog_sql = TABLES_FOLDED_SQL if folded else TABLES_EXACT_SQL
    try:
        catalog_rows, truncated = read_one_past(
            _rows(conn, catalog_sql, (data.database_name, data.database_name, limit + 1)), limit
        )
    except Exception as exc:  # noqa: BLE001 - a catalog failure makes this section unavailable
        return section_dto("tables", "FAILED", _reason(masker, exc))

    io_rows: list[Row] = []
    reasons: list[str] = []
    source = data.capabilities.get("sourceStates", {}).get("table-io", {})
    collection = source.get("collection", "UNKNOWN")
    timing = source.get("timing", "UNKNOWN")
    if collection == "ENABLED":
        io_sql = TABLE_IO_FOLDED_SQL if folded else TABLE_IO_EXACT_SQL
        try:
            io_rows, io_truncated = read_one_past(_rows(conn, io_sql, (data.database_name, limit + 1)), limit)
            truncated = truncated or io_truncated
        except Exception as exc:  # noqa: BLE001 - retain catalog facts when independent I/O evidence is unread
            collection = "UNKNOWN"
            timing = "UNKNOWN"
            reasons.append(f"Table I/O could not be read: {_reason(masker, exc)}")
    elif collection != "ENABLED":
        reasons.append("Table I/O collection is disabled or unknown; operation counts are withheld.")

    if timing != "ENABLED":
        reasons.append("Table I/O timing is disabled or unknown; durations are withheld.")
    if data.object_instrumentation is not None and not data.object_instrumentation.complete:
        reasons.append("Object instrumentation rules are unread or truncated; unmatched object evidence is unknown.")

    usage_by_object = {row.get("instrumentation_name"): row for row in io_rows}
    collections: list[str] = []
    timings: list[str] = []
    for row in catalog_rows:
        key = row.get("instrumentation_name")
        local_collection, local_timing = (
            data.object_instrumentation.for_object(row.get("table_name"))
            if data.object_instrumentation is not None
            else ("UNKNOWN", "UNKNOWN")
        )
        effective_collection = _combine(collection, local_collection)
        effective_timing = _combine(timing, local_timing)
        collections.append(effective_collection)
        timings.append(effective_timing)
        collected = effective_collection == "ENABLED"
        timed = effective_timing == "ENABLED"
        usage = usage_by_object.get(key, {})
        data.tables.append(
            {
                "tableSchema": row.get("table_schema"),
                "tableName": row.get("table_name"),
                "tableType": row.get("table_type"),
                "engine": row.get("engine"),
                "tableRows": _counter(row.get("table_rows")),
                "avgRowLength": _counter(row.get("avg_row_length")),
                "dataLength": _counter(row.get("data_length")),
                "indexLength": _counter(row.get("index_length")),
                "dataFree": _counter(row.get("data_free")),
                "readOperations": _counter(usage.get("read_ops")) if collected else None,
                "writeOperations": _counter(usage.get("write_ops")) if collected else None,
                "totalTimeMs": _milliseconds(usage.get("time"), timed),
            }
        )
    collection = collections[0] if collections and len(set(collections)) == 1 else "UNKNOWN" if collections else collection
    timing = timings[0] if timings and len(set(timings)) == 1 else "UNKNOWN" if timings else timing
    if collection != "ENABLED" and not any("collection" in reason for reason in reasons):
        reasons.append("Table I/O collection is disabled or unknown for retained objects; operation counts are withheld.")
    if timing != "ENABLED" and not any("timing" in reason for reason in reasons):
        reasons.append("Table I/O timing is disabled or unknown for retained objects; durations are withheld.")
    data.capabilities.setdefault("sourceStates", {})["table-io"] = {
        **source,
        "collection": collection,
        "timing": timing,
        "reason": " ".join(reasons) or None,
    }
    data.truncated = data.truncated or truncated
    return section_dto("tables", "AVAILABLE", " ".join(reasons) or None, len(catalog_rows), truncated)


def collect_lock_waits(conn: Any, masker: Masker, limits: RowLimits, data: DataSourceData) -> Dto:
    if data.database_name is None:
        return section_dto("lock-waits", "SKIPPED", "No selected schema is available for lock-wait evidence.")
    if data.capabilities.get("performanceSchema") is not True:
        return section_dto("lock-waits", "SKIPPED", "Performance Schema availability is unknown or disabled.")

    limit = limits.max_lock_waits
    errors: list[str] = []
    locks: list[Dto] = []
    row_source: Dto = {"readability": "READABLE", "collection": "ENABLED", "timing": "NOT_APPLICABLE"}
    try:
        if data.capabilities.get("isMariaDb"):
            prefix = f"`{data.database_name.replace('`', '``')}`."
            sql = (
                ROW_LOCK_WAITS_MARIADB_SQL
                if data.lower_case_table_names not in (None, 0)
                else ROW_LOCK_WAITS_MARIADB_EXACT_SQL
            )
            parameters = (len(prefix), prefix, limit + 1)
        else:
            sql = ROW_LOCK_WAITS_SQL
            parameters = (data.database_name, limit + 1, limit + 1)
        rows, row_truncated = read_one_past(_rows(conn, sql, parameters), limit)
        for row in rows:
            if data.capabilities.get("isMariaDb"):
                row = {
                    **row,
                    "schema_name": data.database_name,
                    "object_name": _locked_object(row.get("lock_table")),
                    "index_name": row.get("index_name"),
                }
            locks.append(
                {
                    "kind": "ROW",
                    "requestingThreadId": _counter(row.get("requesting_thread")),
                    "blockingThreadId": _counter(row.get("blocking_thread")),
                    "schemaName": row.get("schema_name"),
                    "objectName": row.get("object_name"),
                    "indexName": row.get("index_name"),
                    "requestedMode": row.get("requested_mode"),
                    "blockingMode": row.get("blocking_mode"),
                    "status": "WAITING",
                }
            )
    except Exception as exc:  # noqa: BLE001 - metadata evidence remains independently readable
        row_source = {"readability": _readability(exc), "collection": "UNKNOWN", "timing": "NOT_APPLICABLE"}
        row_truncated = False
        errors.append(f"Row-lock waits could not be read: {_reason(masker, exc)}")

    source_states = data.capabilities.setdefault("sourceStates", {})
    source_states["row-lock-waits"] = row_source
    metadata = source_states.get("metadata-locks", {})
    metadata_collection = metadata.get("collection", "UNKNOWN")
    metadata_readability = metadata.get("readability", "UNKNOWN")
    truncated = row_truncated
    if metadata_collection == "ENABLED":
        remaining = limit - len(locks)
        try:
            metadata_rows = _rows(conn, METADATA_LOCKS_SQL, (data.database_name, max(1, remaining + 1)))
            retained, metadata_truncated = read_one_past(metadata_rows, remaining)
            truncated = truncated or metadata_truncated
            locks.extend(
                {
                    "kind": "METADATA",
                    "requestingThreadId": _counter(row.get("requesting_thread")),
                    "blockingThreadId": None,
                    "schemaName": row.get("schema_name"),
                    "objectName": row.get("object_name"),
                    "indexName": None,
                    "requestedMode": row.get("requested_mode"),
                    "blockingMode": None,
                    "status": "PENDING",
                }
                for row in retained
            )
        except Exception as exc:  # noqa: BLE001 - preserve row-lock records on metadata privilege failures
            metadata_readability = _readability(exc)
            metadata_collection = "UNKNOWN"
            errors.append(f"Metadata locks could not be read: {_reason(masker, exc)}")
    else:
        errors.append(
            f"Metadata-lock instrumentation is {metadata_collection.lower()}; an empty metadata-lock list does not establish absence."
        )
    source_states["metadata-locks"] = {
        **metadata,
        "readability": metadata_readability,
        "collection": metadata_collection,
        "timing": metadata.get("timing", "NOT_APPLICABLE"),
    }
    data.lock_waits.extend(locks)
    data.truncated = data.truncated or truncated
    if not locks and errors and row_source["collection"] != "ENABLED" and metadata_collection != "ENABLED":
        return section_dto("lock-waits", "FAILED", " ".join(errors), truncated=truncated)
    return section_dto("lock-waits", "AVAILABLE", " ".join(errors) or None, len(locks), truncated)


def _locked_object(lock_table: Any) -> str | None:
    if not isinstance(lock_table, str):
        return None
    position = 0
    names: list[str] = []
    for expected in ("`", ".`", ""):
        if expected:
            if not lock_table.startswith(expected, position):
                return None
            position += len(expected)
        if expected == "":
            break
        name: list[str] = []
        while position < len(lock_table):
            char = lock_table[position]
            position += 1
            if char != "`":
                name.append(char)
            elif position < len(lock_table) and lock_table[position] == "`":
                name.append("`")
                position += 1
            else:
                break
        names.append("".join(name))
    return names[1] if len(names) == 2 else None


def collect_replication(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    limit = limits.max_replication_channels
    is_mariadb = bool(data.capabilities.get("isMariaDb"))
    reasons: list[str] = []
    readable = 0

    def read_source(source: str, sql: str) -> list[Row] | None:
        nonlocal readable
        try:
            rows = _rows(conn, sql, (limit,))
        except Exception as exc:  # noqa: BLE001 - each source remains independently useful
            reasons.append(f"{source}: {_reason(masker, exc)}")
            return None
        readable += 1
        return rows

    receivers = None if is_mariadb else read_source("replication_connection_status", REPLICATION_RECEIVER_SQL)
    appliers = read_source("replication_applier_status", REPLICATION_APPLIER_SQL)
    coordinators = read_source("replication_applier_status_by_coordinator", REPLICATION_COORDINATOR_SQL)
    workers = read_source("replication_applier_status_by_worker", REPLICATION_WORKER_SQL)

    def by_channel(rows: list[Row] | None) -> dict[str, Row]:
        return {
            str(row.get("channel", row.get("channel_name"))): row
            for row in rows or []
            if row.get("channel", row.get("channel_name")) is not None
        }

    receiver_map = by_channel(receivers)
    applier_map = by_channel(appliers)
    coordinator_map = by_channel(coordinators)
    worker_map = by_channel(workers)
    names = sorted(receiver_map.keys() | applier_map.keys() | coordinator_map.keys() | worker_map.keys())
    truncated = len(names) > limit
    if truncated:
        data.truncated = True
        names = names[:limit]
    if is_mariadb and names:
        reasons.append(
            "MariaDB has no performance_schema.replication_connection_status: receiver (I/O thread) state and "
            "receiver errors are unknown, so no channel error is reported."
        )

    data.replication_channels = []
    for channel_name in names:
        receiver = receiver_map.get(channel_name, {})
        applier = applier_map.get(channel_name, {})
        coordinator = coordinator_map.get(channel_name, {})
        worker = worker_map.get(channel_name, {})
        observed_errors = [
            number
            for number in (
                _integer(receiver.get("error", receiver.get("last_error_number"))),
                _integer(coordinator.get("error")),
                _integer(worker.get("error")),
            )
            if number is not None and number >= 0
        ]
        last_error = max(observed_errors) if observed_errors else None
        zero_is_confirmed = (
            not is_mariadb
            and receivers is not None
            and coordinators is not None
            and workers is not None
        )
        if last_error == 0 and not zero_is_confirmed:
            last_error = None
        message = receiver.get("last_error_message")
        data.replication_channels.append(
            {
                "channel": channel_name,
                "receiverState": receiver.get("state", receiver.get("service_state")),
                "applierState": applier.get("state"),
                "workerCount": _counter(worker.get("workers")),
                "errorCount": _counter(worker.get("errors")),
                "lastErrorNumber": last_error,
                "channelName": channel_name,
                "serviceState": receiver.get("state", receiver.get("service_state")),
                "sourceUuid": receiver.get("source_uuid"),
                "lastErrorMessage": (
                    None if message is None else error_text(masker, message, dialect=Dialect.MYSQL_FAMILY, known=True)
                ),
                "lastErrorTimestamp": receiver.get("last_error_timestamp"),
            }
        )
    status = "AVAILABLE" if readable else "FAILED"
    return section_dto("replication-channels", status, " ".join(reasons) or None,
                       rows=len(data.replication_channels), truncated=truncated)  # fmt: skip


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
    "lock_deadlocks": "InnoDB deadlocks",
    "trx_rseg_history_len": "InnoDB history-list length",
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


def collect_innodb(conn: Any, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    """Project the existing InnoDB status sample and read BootUI's two fixed engine counters."""
    data.innodb = [metric for metric in data.metrics if metric["id"].startswith("Innodb_")]
    reasons: list[str] = []
    status = "AVAILABLE" if data.innodb else "FAILED"
    sql = INNODB_METRICS_MARIADB_SQL if data.capabilities.get("isMariaDb") else INNODB_METRICS_SQL
    try:
        rows = _rows(conn, sql)
    except Exception as exc:  # noqa: BLE001 - keep mapped status metrics when only this source is denied
        reason = _reason(masker, exc)
        reasons.append(f"Could not read allow-listed InnoDB counters: {reason}")
        return section_dto("innodb", status, " ".join(reasons), rows=len(data.innodb))

    status = "AVAILABLE"
    found: set[str] = set()
    for row in rows:
        name = str(row.get("name") or "")
        if name not in ("lock_deadlocks", "trx_rseg_history_len"):
            continue
        found.add(name)
        raw_status = str(row.get("status") or "").strip().lower()
        enabled = raw_status in ("enabled", "1")
        disabled = raw_status in ("disabled", "0")
        value = _counter(row.get("value")) if enabled else None
        data.innodb.append(_metric(name, value))
        if disabled:
            reasons.append(f"InnoDB counter {name} is disabled; sharpit did not enable it.")
        elif not enabled:
            reasons.append(f"InnoDB counter {name} has an unknown enabled state.")
    if len(found) != 2:
        reasons.append("Some allow-listed InnoDB counters were not reported.")
    return section_dto("innodb", status, " ".join(reasons) or None, rows=len(data.innodb))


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
    metric_diagnostics = [d for d in data.diagnostics if d["source"] == f"{data.name}/metrics"]
    metric_reason = " ".join(str(d["message"]) for d in metric_diagnostics if d["message"] is not None) or None
    metric_status = "FAILED" if any(d["level"] == "ERROR" for d in metric_diagnostics) else "AVAILABLE"
    data.sections.append(section_dto("vital-signs", metric_status, metric_reason, rows=len(data.metrics)))

    collectors: dict[str, Callable[[], Dto]] = {
        "sessions": lambda: collect_sessions(conn, masker, limits, data),
        "statements": lambda: collect_statements(conn, masker, limits, data),
        "indexes": lambda: collect_indexes(conn, limits, data, masker),
        "tables": lambda: collect_tables(conn, limits, data, masker),
        "lock-waits": lambda: collect_lock_waits(conn, masker, limits, data),
        "replication-channels": lambda: collect_replication(conn, limits, data, masker),
        "settings": lambda: collect_settings(conn, limits, data, masker),
        "innodb": lambda: collect_innodb(conn, data, masker),
    }
    for section_id, _title in SECTIONS:
        if section_id == "vital-signs":
            continue
        exhausted = budget.exhausted()
        data.sections.append(
            section_dto(section_id, "SKIPPED", BUDGET_SKIPPED) if exhausted else collectors[section_id]()
        )
    return data
