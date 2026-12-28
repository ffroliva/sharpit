"""The answers that the tests of the Oracle page read are the ones the server gives.

``tests/fixtures/oracle/page_answers.json`` holds one answer for each state of the page, taken from the routes over the
stand-in Oracle server. A change of the report fails here until the file is written again:

    python -m tests.fastapi.test_oracle_page_answers
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.collectors.oracle import common, sql_objects, sql_sessions, sql_vitals
from sharpit.engine.masking import Exposure
from sharpit.engine.singleflight import SingleFlight

pytestmark = pytest.mark.needs_sqlalchemy
pytest.importorskip("sqlalchemy")
api = pytest.importorskip("tests.fastapi.test_oracle_api")
double, fake = api.double, api.fake

PAGE = Path(__file__).parents[1] / "fixtures" / "oracle" / "page_answers.json"
FIRST_READ = 1_797_678_000_000
MINUTE = 60_000
STATES = [
    "panel",
    "readOnlyPanel",
    "noDriverPanel",
    "notRead",
    "withoutSqlalchemy",
    "disabled",
    "read",
    "readAgain",
    "partial",
    "leastPrivilege",
    "truncated",
    "metadataOnly",
    "twins",
    "error",
    "policyChanged",
    "busy",
    "refused",
]


def _rows(columns: str, *rows: tuple[Any, ...]) -> tuple[list[str], list[tuple[Any, ...]]]:
    return columns.split(), list(rows)


def _shop() -> Any:
    """A small shop with a blocked session, statements that differ in a literal, and values that nobody measured."""
    server = fake._server()
    server.answers |= {
        sql_vitals.PARAMETERS: _rows(
            "name value ismodified",
            ("statistics_level", "TYPICAL", "FALSE"),
            ("timed_statistics", "TRUE", "FALSE"),
            ("open_cursors", "300", "MODIFIED"),
            ("undo_tablespace", None, None),
        ),
        sql_vitals.NLS_PARAMETERS: _rows(
            "name session_value database_value", ("NLS_SORT", "BINARY", "BINARY"), ("NLS_COMP", "LINGUISTIC", "BINARY")
        ),
        sql_vitals.RESOURCE_LIMITS: _rows(
            "resource_name current_utilization limit_value", ("processes", 47, "300"), ("transactions", 3, " UNLIMITED")
        ),
        sql_vitals.SGA_INFO: _rows("name bytes", ("Shared Pool Size", 268435456)),
        sql_vitals.PGA_STAT: _rows(
            "name value unit", ("total PGA inuse", 88080384, "bytes"), ("over allocation count", None, None)
        ),
        sql_vitals.SCHEMA_INVALID_OBJECTS: _rows("invalid_count", (0,)),
        sql_sessions.SESSIONS: _rows(
            "sid serial# username schemaname status state wait_class event wait_time_micro last_call_et sql_id taddr"
            " module action client_identifier program machine service_name blocking_session_status blocking_instance"
            " blocking_session final_blocking_instance final_blocking_session row_wait_obj#",
            _session(142, "ACTIVE", "enq: TX - row lock contention", "Application", 84213000, blocked_by=87),
            _session(87, "INACTIVE", "SQL*Net message from client", "Idle", 310000000, taddr="0A"),
            _session(99, "ACTIVE", None, None, 12, state="WAITED KNOWN TIME"),
            _session(55, None, None, None, None, state="WAITED SHORT TIME"),
        ),
        sql_sessions.TRANSACTIONS: _rows("addr status age_seconds used_ublk used_urec", (b"\x0a", "ACTIVE", 310, 4, 9)),
        sql_sessions.OPEN_CURSORS_STAT_ID: _rows("stat_id", (5,)),
        sql_sessions.SESSION_OPEN_CURSORS: _rows("sid open_cursors", (142, 12), (87, 0), (99, 3)),
        sql_sessions.CONTENDING_LOCKS: _rows(
            "sid lock_type id1 id2 lmode request block ctime",
            (87, "TX", 655384, 1201, 6, 0, 1, 310),
            (142, "TX", 655384, 1201, 0, 6, 0, 84),
            (87, "TM", 71001, 0, 3, 0, 0, None),
        ),
        sql_sessions.OBJECT_BY_ID: _rows(
            "object_id owner object_name subobject_name object_type", (71001, "APP", "ORDERS", None, "TABLE")
        ),
        sql_sessions.STATEMENTS_SCHEMA_SCOPED: _rows(
            "sql_id plan_hash_value force_matching_signature version_count sql_text executions parse_calls fetches"
            " rows_processed elapsed_time cpu_time user_io_wait_time concurrency_wait_time application_wait_time"
            " buffer_gets disk_reads sorts",
            _statement("7h35uxf5uhmm1", "SELECT id FROM orders WHERE note = 'first'", 9007199254740992),
            _statement("9babjv8yq8ru3", "SELECT id FROM orders WHERE note = 'second'", 9007199254740993),
            _statement("0k8522rmdzg4k", "SELECT id FROM orders WHERE note = 'open", None),
        ),
        sql_objects.TABLES_CATALOG: _rows(
            "schema_name table_name iot_type temporary partitioned num_rows blocks last_analyzed_iso inserts updates"
            " deletes truncated",
            ("APP", "ORDERS", None, "N", "NO", 125000, 2010, "2026-12-09T22:00:00", 420, 17, 0, "NO"),
            ("APP", "ORDER_ITEMS", None, "N", "NO", None, None, None, None, None, None, None),
        ),
        sql_objects.DBA_SEGMENT_SIZES: _rows(
            "segment_name segment_type total_bytes", ("ORDERS", "TABLE", 16777216), ("ORDERS_PK", "INDEX", 3145728)
        ),
        sql_objects.SEGMENT_STATISTICS: _rows(
            "object_name object_type statistic_name stat_value",
            ("ORDERS", "TABLE", "logical reads", 881204),
            ("ORDERS", "TABLE", "row lock waits", 5),
        ),
        sql_objects.INDEXES_CATALOG: _rows(
            "schema_name table_name index_name index_type uniqueness status visibility partitioned orphaned_entries"
            " blevel leaf_blocks distinct_keys clustering_factor last_analyzed_iso",
            (
                "APP",
                "ORDERS",
                "ORDERS_PK",
                "NORMAL",
                "UNIQUE",
                "VALID",
                "VISIBLE",
                "NO",
                "NO",
                1,
                260,
                125000,
                1890,
                None,
            ),
            ("APP", "ORDERS", "ORDERS_NOTE_IX", "NORMAL", "NONUNIQUE", "UNUSABLE", "VISIBLE", "NO", None, *[None] * 5),
        ),
        sql_objects.DBA_INDEX_USAGE_BY_OWNER: _rows(
            "index_name total_access_count total_exec_count total_rows_returned last_used_iso",
            ("ORDERS_PK", 5120, 5120, 5120, "2026-12-10T08:59:00"),
        ),
        sql_objects.DBA_TABLESPACES_METRICS: _rows(
            "tablespace_name contents status block_size used_blocks max_blocks used_percent",
            ("USERS", "PERMANENT", "ONLINE", 8192, 640, 4194302, 0.0152),
            ("TEMP", "TEMPORARY", "ONLINE", 8192, 0, 4194302, 0),
            ("ARCHIVE", "PERMANENT", "READ ONLY", None, None, None, None),
        ),
        sql_objects.DBA_DATA_FILES_ROLLUP: _rows(
            "tablespace_name allocated_bytes max_bytes any_autoextensible", ("USERS", 7340032, 34359721984, 1)
        ),
        sql_objects.UNDO_INTERVALS: _rows(
            "begin_time_iso end_time_iso undoblks txncount maxquerylen maxqueryid ssolderrcnt nospaceerrcnt"
            " tuned_undoretention",
            ("2026-12-10T08:50:00", "2026-12-10T09:00:00", 184, 612, 1204, "0k8522rmdzg4k", 1, 0, 1800),
            ("2026-12-10T08:40:00", "2026-12-10T08:50:00", 90, 455, None, None, None, None, None),
        ),
    }
    _count(server, reads=9007199254740993, waits=5, waited=250000)
    return server


def _session(
    sid: int,
    status: str | None,
    event: str | None,
    wait_class: str | None,
    waited: int | None,
    *,
    state: str | None = "WAITING",
    taddr: str | None = None,
    blocked_by: int | None = None,
) -> tuple[Any, ...]:
    blocker = ("VALID", 1, blocked_by, 1, blocked_by) if blocked_by else ("NO HOLDER", None, None, None, None)
    client = ("checkout", None, None, "python", "web-1", "freepdb1")
    row = (sid, sid * 11, "APP", "APP", status, state, wait_class, event, waited, 84, "7h35uxf5uhmm1", taddr)
    return (*row, *client, *blocker, 71001 if blocked_by else -1)


def _statement(sql_id: str, text: str, gets: int | None) -> tuple[Any, ...]:
    signature = 18446744073709551610 if gets else 0
    return (sql_id, 1388734953, signature, 1, text, 40, 4, 400, 4000, 820000, 510000, 90000, 0, 0, gets, 12, 0)


def _count(server: Any, *, reads: int, waits: int, waited: int) -> None:
    fake._counters(server, waits=waits, waited=waited)
    server.answers[sql_vitals.SYSSTAT_CONTAINER] = _rows(
        "name value", ("session logical reads", reads), ("physical reads", 0), ("user commits", 1204)
    )
    server.answers[sql_vitals.TIME_MODEL_CONTAINER] = _rows(
        "stat_name value", ("DB time", waited * 40), ("DB CPU", waited * 8), ("parse time elapsed", waited)
    )


def _refuse(server: Any, code: str, *statements: str) -> None:
    server.answers |= dict.fromkeys(statements, double._ora(code))


def page_answers(patch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every state of the page, from the routes."""
    clock = SimpleNamespace(ms=FIRST_READ)
    patch.setattr(common, "time", SimpleNamespace(time_ns=lambda: clock.ms * 1_000_000))
    answers: dict[str, Any] = {}

    server = _shop()
    client, ctx = api._app(server)
    answers["panel"] = api._panel(client)
    answers["notRead"] = client.get(api.URL).json()
    answers["read"] = client.post(api.READ).json()
    clock.ms += MINUTE
    _count(server, reads=9007199254740995, waits=8, waited=400000)
    answers["readAgain"] = client.post(api.READ).json()
    release = ctx.lazy("singleflight:oracle-read", SingleFlight).try_acquire("oracle-read")
    answers["busy"] = client.post(api.READ).json()
    release()
    fake._expose(ctx, Exposure.METADATA_ONLY)
    answers["policyChanged"] = client.get(api.URL).json()

    def read(change: Callable[[Any], None] | None = None, **options: Any) -> Any:
        shop = _shop()
        if change is not None:
            change(shop)
        return api._app(shop, **options)[0].post(api.READ).json()

    answers["metadataOnly"] = read(expose_values="METADATA_ONLY")
    answers["truncated"] = read(oracle_max_statements=2)
    answers["partial"] = read(_partly)
    answers["leastPrivilege"] = read(_tier_one)
    answers["error"] = read(lambda shop: setattr(shop, "is_dba", "TRUE"))
    answers["twins"] = _twins()

    client, _ctx = api._app(_shop(), read_only=True)
    answers["readOnlyPanel"], answers["refused"] = api._panel(client), client.post(api.READ).json()
    answers["disabled"] = api._client()[0].post(api.READ).json()

    real = api.importlib.metadata.distribution

    def distribution(name: str) -> Any:
        if name == "oracledb":
            raise api.importlib.metadata.PackageNotFoundError(name)
        return real(name)

    with patch.context() as without:
        without.setattr(api.importlib.metadata, "distribution", distribution)
        answers["noDriverPanel"] = api._panel(api._client()[0])
    with patch.context() as without:
        without.setattr(api.service.sqla, "unavailable_reason", lambda: "SQLAlchemy is not installed")
        answers["withoutSqlalchemy"] = api._client()[0].get(api.URL).json()
    return {state: answers[state] for state in STATES}


def _partly(server: Any) -> None:
    """The time of one statement ran out, one view is refused, and one adds to a section that stays."""
    _refuse(server, "ORA-01013", sql_objects.WAIT_EVENTS_CONTAINER)
    _refuse(server, "ORA-00942", sql_sessions.SESSIONS, sql_objects.UNDO_INTERVALS)


def _tier_one(server: Any) -> None:
    """An account without a grant, in the schema of another user: it sees the catalog only."""
    columns, rows = server.answers[fake.queries.SESSION_CONTEXT]
    row = dict(zip(columns, rows[0], strict=True)) | {"session_user": "APP_RUNTIME"}
    server.answers[fake.queries.SESSION_CONTEXT] = fake._row(**row)
    granted = {
        fake.queries.VERSION_V_DOLLAR,
        fake.queries.SESSION_CONTEXT,
        sql_vitals.NLS_PARAMETERS,
        sql_vitals.SCHEMA_INVALID_OBJECTS,
        sql_sessions.STATEMENTS_CONTAINER_FALLBACK,
        sql_objects.TABLES_CATALOG,
        sql_objects.INDEXES_CATALOG,
    }
    columns, rows = server.answers[sql_sessions.STATEMENTS_SCHEMA_SCOPED]
    text = columns.index("sql_text")
    server.answers[sql_sessions.STATEMENTS_CONTAINER_FALLBACK] = (
        [column for column in columns if column != "sql_text"],
        [(*row[:text], *row[text + 1 :]) for row in rows],
    )
    views = [sql for sql in fake._sent() if sql not in granted and ("V_$" in sql or "SYS.DBA_" in sql)]
    _refuse(server, "ORA-00942", *views)


def _twins() -> Any:
    """Two engines whose names look the same once the password in them is masked, and one of another database."""
    engines = [(f"password={name}", fake._one(_shop())[1]) for name in ("first", "second")]
    return api._client(*engines, ("reports", api._engine_of("postgresql")))[0].post(api.READ).json()


@pytest.fixture(scope="module")
def answers() -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        return page_answers(patch)


@pytest.mark.parametrize("state", STATES)
def test_the_page_is_tested_with_the_answers_of_the_server(answers: dict[str, Any], state: str) -> None:
    assert answers[state] == json.loads(PAGE.read_text(encoding="utf-8"))[state]


def test_the_file_holds_no_other_state() -> None:
    assert list(json.loads(PAGE.read_text(encoding="utf-8"))) == STATES


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patched:
        recorded = page_answers(patched)
    PAGE.write_text(json.dumps(recorded, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
