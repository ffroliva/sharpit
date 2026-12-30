"""The SQL statements of the server that took the most time, as the ``oracle`` panel shows them."""

from __future__ import annotations

import re
from collections import Counter

from sharpit.engine.collectors.oracle import sql_sessions as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, SCHEMA, Outcome, State, grant_hint
from sharpit.engine.collectors.oracle.dto import Statement
from sharpit.engine.collectors.oracle.queries import Row, Rows
from sharpit.engine.collectors.oracle.querytext import oracle_query_text
from sharpit.engine.collectors.oracle.values import counter, integer, micros_to_millis, multiply_exact, ratio

_STATS = "SYS.V_$SQLSTATS"
_AREA = "SYS.V_$SQLAREA"
_CURSORS = "SYS.V_$SQL"
_HELD = 1000  # the size of SQL_TEXT: a longer statement is cut there, and no column says so
_MAY_BE_CUT = 990  # bytes: 23.26 was measured to keep 1,000 of them; one that drops a cut character keeps fewer
_PART_OF_A_BOOLEAN = re.compile(r"(?<![\w$#.])(?:t(?:ru?)?|f(?:a(?:ls?)?)?)$", re.IGNORECASE)


def collect(state: State) -> None:
    if state.is_lost("statements"):
        return
    section, schema = state.sections["statements"], state.current_schema
    if schema is None:
        section.skipped = True
        section.reason("CURRENT_SCHEMA was not reported; statement ranking was skipped.")
        return
    rows = _read(state, schema)
    if rows is None:
        return
    variants = Counter(_signature(row) for row in rows.values)
    for row in rows.values:
        state.statements.append(_statement(state, row, schema if section.scope == SCHEMA else None, variants))


def _read(state: State, schema: str) -> Rows | None:
    """The statements of the schema, or of the whole container when the views that name the schema are denied."""
    section, binds, cap = state.sections["statements"], {"schema": schema}, state.limits.max_statements
    scoped = state.query("statements", _STATS, sql.STATEMENTS_SCHEMA_SCOPED, binds, cap, SCHEMA)
    if scoped.rows is not None:
        return scoped.rows
    if not scoped.denied:
        state.give_up("statements", scoped)
        return None
    area = state.query("statements", _AREA, sql.STATEMENTS_SQLAREA_FALLBACK, binds, cap, SCHEMA)
    if area.rows is not None:
        section.unread.clear()  # the other view has the same statements
        return area.rows
    whole = state.query("statements", _STATS, sql.STATEMENTS_CONTAINER_FALLBACK, {}, cap, CONTAINER)
    if whole.rows is None:
        denied = whole.denied and area.denied
        state.give_up("statements", Outcome(None, denied, whole.reason), _STATS, _CURSORS)
        return None
    state.record_capability(
        _CURSORS, SCHEMA, "DENIED", f"Object {_CURSORS} is missing or inaccessible to the connected account."
    )
    section.scope = CONTAINER
    if not area.denied:
        section.reason(area.reason)
    section.reason(
        f"{f'{_CURSORS} and {_AREA} are' if area.denied else f'{_CURSORS} is'} inaccessible, so {_STATS} could not be "
        "filtered to CURRENT_SCHEMA; showing container-wide statements. Their text is withheld, because statements "
        "that can hold a password could not be filtered out."
    )
    section.suggest(grant_hint(_STATS, _CURSORS))
    return whole.rows


def _signature(row: Row) -> str | None:
    """What statements share that differ in their literals only; the server gives 0 to those without one."""
    signature = counter(row["force_matching_signature"])
    return None if signature == "0" else signature


def _text(state: State, raw: str | None) -> str | None:
    """The text without its literals, or None. It may have been cut, so the reader is not told that an open end is
    fine: a literal, a quoted name or a comment without its end gives no text, however long the text is."""
    if raw is None or len(raw) > _HELD:
        return None
    if len(raw.encode("utf-8", "replace")) >= _MAY_BE_CUT and _PART_OF_A_BOOLEAN.search(raw):
        return None
    return oracle_query_text(state.masker, raw, state.exposure, cut=False)


def _statement(state: State, row: Row, schema: str | None, variants: Counter[str | None]) -> Statement:
    """One statement; ``schema`` is None when it was read from the whole container, and then it has no text."""

    def millis(column: str) -> float | None:
        return micros_to_millis(state.micros(row[column]), True)

    executions, fetches, processed = counter(row["executions"]), counter(row["fetches"]), counter(row["rows_processed"])
    signature = _signature(row)
    return {
        "sqlId": state.text(row["sql_id"]),
        "planHashValue": counter(row["plan_hash_value"]),
        "forceMatchingSignature": counter(row["force_matching_signature"]),
        "literalVariantCount": None if signature is None else variants[signature],
        "planCount": integer(row["version_count"]),
        "schemaName": state.exposed("oracle.schema", schema),
        "scope": CONTAINER if schema is None else SCHEMA,
        "sqlText": None if schema is None else _text(state, row["sql_text"]),
        "executions": executions,
        "parseCalls": counter(row["parse_calls"]),
        "fetches": fetches,
        "rowsProcessed": processed,
        "rowsPerFetch": ratio(processed, fetches, 1),
        "totalElapsedMs": millis("elapsed_time"),
        "averageElapsedMs": ratio(state.micros(row["elapsed_time"]), multiply_exact(executions, 1000), 6),
        "cpuTimeMs": millis("cpu_time"),
        "userIoWaitMs": millis("user_io_wait_time"),
        "concurrencyWaitMs": millis("concurrency_wait_time"),
        "applicationWaitMs": millis("application_wait_time"),
        "bufferGets": counter(row["buffer_gets"]),
        "diskReads": counter(row["disk_reads"]),
        "sorts": counter(row["sorts"]),
    }
