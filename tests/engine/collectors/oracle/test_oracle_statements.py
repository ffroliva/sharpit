"""The SQL statements of the server. ``ORDERS`` are the rows of BootUI's ``FakeOracleServer``. The other rows are
constructed for one rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, oracle_error, state, undecodable

from sharpit.engine.collectors.oracle import sql_sessions as sql
from sharpit.engine.collectors.oracle import statements
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.collectors.oracle.safety import MARKER
from sharpit.engine.masking import MASK, Exposure, Masker

COLUMNS = (
    "sql_id",
    "plan_hash_value",
    "force_matching_signature",
    "version_count",
    "sql_text",
    "executions",
    "parse_calls",
    "fetches",
    "rows_processed",
    "elapsed_time",
    "cpu_time",
    "user_io_wait_time",
    "concurrency_wait_time",
    "application_wait_time",
    "buffer_gets",
    "disk_reads",
    "sorts",
)
SIGNATURE = 18446744073709551610
FIRST = "SELECT * FROM ORDERS WHERE SECRET = 'hunter2' AND CODE = q'[O'Brien]'"
SECOND = "SELECT * FROM ORDERS WHERE SECRET = 'other' AND CODE = 'Smith'"
SCRUBBED = "SELECT * FROM ORDERS WHERE SECRET = ? AND CODE = ?"
MASKED = f"SELECT * FROM ORDERS WHERE SECRET = {MASK} AND CODE = ?"  # the masker hides what a SECRET is compared with
ORDERS = [
    ("sql0000000001", 111222333, SIGNATURE, 1, FIRST, 50, 50, 100, 1000, 250000, 120000, 80000, 0, 50000, 4000, 25, 2),
    ("sql0000000002", 111222333, SIGNATURE, 1, SECOND, 10, 10, 10, 100, 50000, 30000, 20000, 0, 0, 800, 5, 1),
]
SCHEMA = "STATEMENTS_SCHEMA_SCOPED"
AREA = "STATEMENTS_SQLAREA_FALLBACK"
CONTAINER = "STATEMENTS_CONTAINER_FALLBACK"
DENIED = "ORA-00942"
LATE = "DPY-4024"
Rows = list[tuple[Any, ...]]


def _row(**change: Any) -> tuple[Any, ...]:
    return tuple((dict(zip(COLUMNS, ORDERS[0], strict=True)) | change).values())


def _without_text(rows: Rows) -> tuple[tuple[str, ...], Rows]:
    """The columns and rows of the statement that does not ask for the text."""
    at = COLUMNS.index("sql_text")
    return COLUMNS[:at] + COLUMNS[at + 1 :], [row[:at] + row[at + 1 :] for row in rows]


def _collect(rows: Rows, *errors: str | None, **options: Any) -> State:
    """``errors`` are the codes of the first statements in the order of the fallback; the next one answers."""
    names = (SCHEMA, AREA, CONTAINER)
    answers: dict[str, Any] = {getattr(sql, name): (COLUMNS, rows) for name in (SCHEMA, AREA)}
    answers[getattr(sql, CONTAINER)] = _without_text(rows)
    answers |= {getattr(sql, name): oracle_error(code) for name, code in zip(names, errors, strict=False) if code}
    current = state(FakeOracleConnection(answers), **options)
    current.timed = True
    statements.collect(current)
    return current


def _section(current: State) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == "statements")


def _sent(current: State) -> list[str]:
    known = {getattr(sql, name): name for name in (SCHEMA, AREA, CONTAINER)}
    return [known[sent] for sent, _binds in current.conn.sent]


def _texts(current: State) -> list[str | None]:
    return [statement["sqlText"] for statement in current.statements]


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
@pytest.mark.parametrize(
    ("exposure", "mask", "text"),
    [(Exposure.FULL, True, SCRUBBED), (Exposure.MASKED, False, SCRUBBED), (Exposure.MASKED, True, MASKED)],
)
def test_the_statements_of_the_schema_without_their_literals(exposure: Exposure, mask: bool, text: str) -> None:
    current = _collect(ORDERS, masker=Masker(exposure, mask), exposure=exposure)
    assert _texts(current) == [text] * 2
    assert [(s["literalVariantCount"], s["rowsPerFetch"]) for s in current.statements] == [(2, 10.0), (2, 10.0)]
    assert current.conn.sent == [(getattr(sql, SCHEMA), {"schema": "APP", "cap": 101})]


def test_the_numbers_of_a_statement() -> None:
    current = _collect(ORDERS[:1])
    assert current.statements == [
        {
            "sqlId": "sql0000000001",
            "planHashValue": "111222333",
            "forceMatchingSignature": "18446744073709551610",
            "literalVariantCount": 1,
            "planCount": 1,
            "schemaName": "APP",
            "scope": "SELECTED_SCHEMA",
            "sqlText": MASKED,
            "executions": "50",
            "parseCalls": "50",
            "fetches": "100",
            "rowsProcessed": "1000",
            "rowsPerFetch": 10.0,
            "totalElapsedMs": 250.0,
            "averageElapsedMs": 5.0,
            "cpuTimeMs": 120.0,
            "userIoWaitMs": 80.0,
            "concurrencyWaitMs": 0.0,
            "applicationWaitMs": 50.0,
            "bufferGets": "4000",
            "diskReads": "25",
            "sorts": "2",
        }
    ]
    assert (_section(current)["status"], _section(current)["reason"]) == ("AVAILABLE", None)


@pytest.mark.parametrize(
    ("change", "variants", "average"),
    [
        ({"force_matching_signature": 0}, None, 5.0),
        ({"force_matching_signature": None}, None, 5.0),
        ({"executions": 0}, 1, None),
        ({"executions": 3, "elapsed_time": 1000}, 1, 0.333333),
        ({"elapsed_time": None}, 1, None),
    ],
)
def test_a_count_of_variants_and_an_average_need_their_numbers(
    change: dict[str, Any], variants: int | None, average: float | None
) -> None:
    current = _collect([_row(**change)])
    assert [(s["literalVariantCount"], s["averageElapsedMs"]) for s in current.statements] == [(variants, average)]


@pytest.mark.parametrize(
    ("timed", "times"), [(True, (250.0, 5.0, 0.0)), (None, (250.0, 5.0, None)), (False, (None, None, None))]
)
def test_a_time_that_was_not_measured_is_unknown(timed: bool | None, times: tuple[float | None, ...]) -> None:
    current = state(FakeOracleConnection({getattr(sql, SCHEMA): (COLUMNS, ORDERS[:1])}))
    current.timed = timed
    statements.collect(current)
    shown = [(s["totalElapsedMs"], s["averageElapsedMs"], s["concurrencyWaitMs"]) for s in current.statements]
    assert shown == [times]
    assert [s["executions"] for s in current.statements] == ["50"]


# ---- where the statements come from ---------------------------------------------------------------------------------


def test_without_the_cursors_the_statements_come_from_the_sql_area() -> None:
    current = _collect(ORDERS, DENIED)
    assert _sent(current) == [SCHEMA, AREA]
    assert [(s["scope"], s["schemaName"]) for s in current.statements] == [("SELECTED_SCHEMA", "APP")] * 2
    assert _texts(current) == [MASKED] * 2
    assert (_section(current)["reason"], _section(current)["scope"]) == (None, "SELECTED_SCHEMA")


def test_the_statements_of_the_whole_container_have_numbers_and_no_text() -> None:
    current = _collect(ORDERS, DENIED, DENIED)
    assert _sent(current) == [SCHEMA, AREA, CONTAINER]
    assert _texts(current) == [None] * 2
    assert [(s["scope"], s["schemaName"], s["bufferGets"]) for s in current.statements] == [
        ("CONTAINER", None, "4000"),
        ("CONTAINER", None, "800"),
    ]
    section = _section(current)
    assert (section["status"], section["scope"]) == ("AVAILABLE", "CONTAINER")
    assert section["reason"] == (
        "SYS.V_$SQL and SYS.V_$SQLAREA are inaccessible, so SYS.V_$SQLSTATS could not be filtered to CURRENT_SCHEMA; "
        "showing container-wide statements. Their text is withheld, because statements that can hold a password could "
        "not be filtered out."
    )
    assert "GRANT READ ON SYS.V_$SQLSTATS, SYS.V_$SQL TO" in section["hint"]


def test_a_sql_area_that_timed_out_is_not_called_inaccessible() -> None:
    reason = _section(_collect(ORDERS, DENIED, LATE))["reason"]
    assert str(reason).startswith(
        "Time budget or statement timeout reached while reading SYS.V_$SQLAREA; missing rows are unknown. "
        "SYS.V_$SQL is inaccessible, so SYS.V_$SQLSTATS could not"
    )


def test_container_fallback_marks_sqlstats_readable_and_records_v_sql_denied() -> None:
    current = _collect(ORDERS[:1], DENIED, DENIED)
    capabilities = {cap["source"]: cap["readability"] for cap in data_source(current)["capabilities"]}
    assert len(current.statements) == 1
    assert capabilities["SYS.V_$SQLSTATS"] == "READABLE"
    assert capabilities["SYS.V_$SQL"] == "DENIED"
    assert capabilities["SYS.V_$SQLAREA"] == "DENIED"


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
@pytest.mark.parametrize(
    ("errors", "status", "granted"),
    [
        ((DENIED, DENIED, DENIED), "SKIPPED", True),
        ((DENIED, DENIED, LATE), "FAILED", False),
        ((DENIED, LATE, DENIED), "FAILED", False),
        ((LATE,), "FAILED", False),
    ],
)
def test_statements_that_were_not_read(errors: tuple[str, ...], status: str, granted: bool) -> None:
    current = _collect(ORDERS, *errors)
    assert _sent(current) == [SCHEMA, AREA, CONTAINER][: len(errors)]
    assert current.statements == []
    section = _section(current)
    assert section["status"] == status
    assert "SYS.V_$SQLSTATS" in section["reason"]
    assert ("GRANT READ ON SYS.V_$SQLSTATS, SYS.V_$SQL TO" in str(section["hint"])) is granted


@pytest.mark.parametrize("name", [SCHEMA, AREA])
def test_only_queries_dml_and_blocks_are_asked_for(name: str) -> None:
    assert "command_type IN (2, 3, 6, 7, 47, 189)" in getattr(sql, name)


@pytest.mark.parametrize("name", [SCHEMA, AREA, CONTAINER])
def test_the_statements_of_sharpit_are_left_out(name: str) -> None:
    """By how they begin: a statement of the application that holds the marker further on stays."""
    assert "sql_text NOT LIKE '/* sharpit:%'" in getattr(sql, name)
    assert MARKER.startswith("/* sharpit:")


def test_the_text_of_the_whole_container_does_not_leave_the_server() -> None:
    columns = getattr(sql, CONTAINER).partition(" FROM ")[0]
    assert "sql_id" in columns
    assert "sql_text" not in columns


# ---- the text -------------------------------------------------------------------------------------------------------


def _filled(size: int, end: str) -> str:
    """A query of ``size`` characters that ends with ``end``; one of 600 has more than 1,000 bytes."""
    start, filler = "select a from t where b = '", "é" if size == 600 else "x"
    return f"{start}{filler * (size - len(start) - len(end) - 1)}'{end}"


@pytest.mark.parametrize(
    ("size", "end", "shown"),
    [
        (1000, " and c = 'hunt", None),
        (1000, " and c = q'[hunt", None),
        (1000, " and c = n'hunt", None),
        (1000, ' and "hunt', None),
        (1000, " /* hunt", None),
        (600, " and c = 'hunt", None),  # over 1,000 bytes, which end before 1,000 characters
        (80, " and c = 'hunt", None),
        (1000, " and c = tru", None),
        (1000, " and c = F", None),
        (1000, " and c = 12", "select a from t where b = ? and c = ?"),
        (1000, " and c = 'hunt'", "select a from t where b = ? and c = ?"),
        (1000, " and c = d.t", "select a from t where b = ? and c = d.t"),
        (1000, " and c = draft", "select a from t where b = ? and c = draft"),
        (80, " and c = f", "select a from t where b = ? and c = f"),
        (1001, " and c = 12", None),
        (512 * 1024, " and c = 12", None),
    ],
)
def test_a_text_that_the_server_cut_inside_a_literal_is_not_shown(size: int, end: str, shown: str | None) -> None:
    current = _collect([_row(sql_text=_filled(size, end))])
    assert _texts(current) == [shown]
    assert [s["bufferGets"] for s in current.statements] == ["4000"]


@pytest.mark.parametrize("raw", [None, "", "ALTER SYSTEM SET x = 1"])
def test_a_text_the_reader_refuses_keeps_its_numbers(raw: str | None) -> None:
    current = _collect([_row(sql_text=raw)])
    assert [(s["sqlText"], s["executions"]) for s in current.statements] == [(None, "50")]


def test_metadata_only_shows_neither_the_text_nor_the_schema() -> None:
    hidden = Exposure.METADATA_ONLY
    current = _collect(ORDERS[:1], masker=Masker(hidden, True), exposure=hidden)
    assert [(s["sqlText"], s["schemaName"], s["sqlId"]) for s in current.statements] == [(None, MASK, "sql0000000001")]


# ---- what was not read ----------------------------------------------------------------------------------------------


def test_more_statements_than_the_limit_are_truncated() -> None:
    current = _collect(ORDERS, limits=RowLimits(max_statements=1))
    assert [s["sqlId"] for s in current.statements] == ["sql0000000001"]
    assert _section(current)["truncated"] is True


HIDDEN = "SELECT * FROM t WHERE a = 'hunter2"
BROKEN = undecodable(HIDDEN)
UNDECODED = "The driver could not decode a text; completed rows are retained and remaining rows are unknown."


@pytest.mark.parametrize(
    ("answer", "kept"),
    [((COLUMNS, [ORDERS[0], BROKEN, ORDERS[1]]), ["sql0000000001"]), (BROKEN, [])],
    ids=["while the rows are fetched", "while the statement is sent"],  # the asyncio adapter fetches when it sends
)
def test_a_text_that_cannot_be_decoded_does_not_end_the_read(answer: Any, kept: list[str]) -> None:
    current, raised = state(FakeOracleConnection({getattr(sql, SCHEMA): answer})), None
    try:
        statements.collect(current)
    except UnicodeError as error:
        raised = error
    assert raised is None
    assert [s["sqlId"] for s in current.statements] == kept
    assert (_section(current)["status"], _section(current)["reason"]) == ("AVAILABLE", UNDECODED)
    assert data_source(current)["status"] == "PARTIAL"
    assert "hunter2" not in str(data_source(current))


def test_a_schema_that_is_not_known_has_no_ranking() -> None:
    current = _collect(ORDERS, context={"con_id": "3"})
    assert (_section(current)["status"], current.conn.sent) == ("SKIPPED", [])
    assert _section(current)["reason"] == "CURRENT_SCHEMA was not reported; statement ranking was skipped."


def test_after_a_lost_connection_the_statements_are_skipped() -> None:
    current = state()
    current.lost = True
    statements.collect(current)
    assert (_section(current)["status"], current.conn.sent) == ("SKIPPED", [])
    assert _section(current)["reason"] == "Not queried after connection failure."
