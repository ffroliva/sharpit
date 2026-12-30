"""``oracle_report`` and ``read_oracle``: what a read borrows, what it gives back, and what the report says about it.

The engines are real SQLAlchemy engines over the stand-in driver of the read-only tests, so every read here passes the
read-only transaction, the check of the account and the application's pool.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
import threading
from collections.abc import Callable
from functools import cache
from types import SimpleNamespace
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import undecodable
from tests.engine.collectors.oracle.test_queries_safety import PACKAGE, statements
from tests.engine.postgresql.fakes import FakeRegistry

from sharpit.engine import dbread, sqla
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.oracle import common, identity, queries, service, sql_objects, sql_sessions, sql_vitals
from sharpit.engine.collectors.oracle.service import oracle_report, read_oracle
from sharpit.engine.context import SharpitContext
from sharpit.engine.masking import MASK, Exposure, Masker
from sharpit.engine.singleflight import ActionBusy, SingleFlight
from sharpit.engine.sqla import readonly
from sharpit.settings import load_settings

pytestmark = pytest.mark.needs_sqlalchemy
pytest.importorskip("sqlalchemy")
double = pytest.importorskip("tests.engine.test_sqla_read_only_oracle")

LAST = sql_objects.UNDO_INTERVALS
SLOW = sql_vitals.PGA_STAT
SESSION = {
    "current_schema": "APP",
    "session_user": "APP",
    "con_name": "FREEPDB1",
    "con_id": "3",
    "instance_number": "1",
    "instance_name": "FREE",
    "db_name": "FREE",
    "service_name": "freepdb1",
    "database_role": "PRIMARY",
    "sid": "99",
}
POOL_FULL = "The application's connection pool had no free connection in time, so sharpit did not read this datasource."
NO_CONNECTION = (
    "sharpit got no connection in time: the application's connection pool was full or the server did not answer."
)
SECRETS = ("scott", "tiger", "db.internal", "text of the driver", "hunter2")


class _Introspector:
    def app_info(self) -> Any:
        return None

    def routes(self) -> list[Any]:
        return []

    def providers(self) -> list[Any]:
        return []


@cache
def _sent() -> tuple[str, ...]:
    return tuple(statements(PACKAGE).values())


def _row(**columns: Any) -> tuple[list[str], list[Any]]:
    return list(columns), [tuple(columns.values())]


def _server(**options: Any) -> Any:
    """An Oracle Database 26ai with a container, an instance and a few counters; the other views are empty."""
    server = double._Server(**{"slow_on": SLOW, "pause": 0, **options})
    server.fail = {sql: list(codes) for sql, codes in server.fail.items()}  # used up, one by one
    server.answers = {
        **{sql: (["dummy"], []) for sql in _sent()},
        queries.VERSION_V_DOLLAR: _row(banner="Oracle AI Database 26ai Free Release 23.26.0.0.0 - Develop"),
        queries.SESSION_CONTEXT: _row(**SESSION),
        sql_vitals.PARAMETERS: (["name", "value", "ismodified"], [("statistics_level", "TYPICAL", "FALSE")]),
        sql_vitals.INSTANCE_INFO: _row(
            instance_number=1, instance_name="FREE", startup_time_iso="2026-12-10T07:00:00", parallel="NO"
        ),
    }
    _opened(server, "2026-12-10T08:00:00")
    _counters(server)
    return server


def _opened(server: Any, at: str) -> None:
    server.answers[sql_vitals.CONTAINER_INFO] = _row(open_time_iso=at, total_size=1073741824)


def _counters(server: Any, reads: int = 1000, time: int = 600000, waits: int = 5, waited: int = 250000) -> None:
    server.answers[sql_vitals.SYSSTAT_CONTAINER] = _row(name="session logical reads", value=reads)
    server.answers[sql_vitals.TIME_MODEL_CONTAINER] = _row(stat_name="DB time", value=time)
    server.answers[sql_objects.WAIT_EVENTS_CONTAINER] = _row(
        wait_class="Application",
        event="enq: TX - row lock contention",
        total_waits=waits,
        total_timeouts=0,
        time_waited_micro=waited,
    )


def _ctx(*engines: tuple[str, Any]) -> SharpitContext:
    activation = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())
    ctx = SharpitContext(load_settings({"config_scan": False}, {}), activation, _Introspector())
    ctx.capture.engine_registry = FakeRegistry(  # type: ignore[assignment]
        *((name, getattr(engine, "sync_engine", engine)) for name, engine in engines)
    )
    return ctx


async def _warm(server: Any, engine: Any) -> None:
    """SQLAlchemy asks its own questions on the first connection; the log and the faults begin after them."""
    if engine.dialect.is_async:
        async with engine.connect():
            pass
    else:
        with engine.connect():
            pass
    server.log.clear()
    server.armed = True


def _one(server: Any, driver: str = "oracledb", **options: Any) -> tuple[SharpitContext, Any]:
    engine = double._engine(server, driver, **options)
    asyncio.run(_warm(server, engine))
    return _ctx(("orders", engine)), engine


def _read(ctx: SharpitContext) -> Any:
    return asyncio.run(read_oracle(ctx))


def _expose(ctx: SharpitContext, exposure: Exposure) -> None:
    ctx.settings = dataclasses.replace(ctx.settings, expose_values=exposure)
    ctx.masker = Masker(exposure, True)


def _shown(report: Any) -> dict[str, Any]:
    return {
        "status": report["status"],
        "message": report["message"],
        "sources": [(source["name"], source["status"], source["message"]) for source in report["dataSources"]],
        "diagnostics": report["diagnostics"],
    }


def _failed(message: str) -> dict[str, Any]:
    return {
        "status": "ERROR",
        "message": "No Oracle datasource produced usable observations.",
        "sources": [("orders", "ERROR", message)],
        "diagnostics": [],
    }


async def _until(condition: Callable[[], bool]) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + 10
    while not condition():
        if loop.time() > end:
            return False
        await asyncio.sleep(0.005)
    return True


async def _busy(ctx: SharpitContext) -> bool:
    try:
        await read_oracle(ctx)
    except ActionBusy:
        return True
    return False


def _free(ctx: SharpitContext) -> bool:
    return not ctx.lazy("singleflight:oracle-read", SingleFlight).active


@pytest.fixture(params=["oracledb", "oracledb_async"])
def driver(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The time of day of a read, in milliseconds."""
    now = SimpleNamespace(ms=10_000)
    monkeypatch.setattr(common, "time", SimpleNamespace(time_ns=lambda: now.ms * 1_000_000))
    return now


@pytest.fixture
def ticks(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The clock of the read budget, in seconds; it stands still until a test moves it."""
    now = SimpleNamespace(s=0.0)
    monkeypatch.setattr(service, "_clock", lambda: now.s)
    return now


# --- the report without a read ---------------------------------------------------------------------------------------


# ported: OracleInsightServiceTests.initialReportAndPolicyInvalidationNeverBorrowConnection
def test_the_first_report_and_a_changed_exposure_never_borrow_a_connection() -> None:
    server = _server()
    ctx, _engine = _one(server)
    first = oracle_report(ctx)
    assert (first["status"], first["message"]) == (
        "NOT_READ",
        "No Oracle read has run. Run Oracle read explicitly to contact existing SQLAlchemy engines.",
    )
    assert server.log == []

    assert _read(ctx)["status"] == "READ"
    assert server.log.count("SET TRANSACTION READ ONLY") == 1
    assert oracle_report(ctx)["status"] == "READ"

    _expose(ctx, Exposure.METADATA_ONLY)
    invalidated = oracle_report(ctx)
    assert (invalidated["status"], invalidated["message"]) == (
        "NOT_READ",
        "Exposure policy changed; the cached report was invalidated without contacting Oracle.",
    )
    assert invalidated["dataSources"] == []
    assert server.log.count("SET TRANSACTION READ ONLY") == 1


def test_a_report_looks_for_no_engine_and_has_no_side_effect(no_side_effects: Any) -> None:
    ctx = _ctx()
    assert oracle_report(ctx)["status"] == "NOT_READ"
    assert ctx.capture.engine_registry.calls == 0  # type: ignore[union-attr]
    assert ctx.peek("oracle") is None


def test_without_sqlalchemy_nothing_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    ctx, _engine = _one(server)
    monkeypatch.setattr(sqla, "unavailable_reason", lambda: "SQLAlchemy is not installed")
    for report in (oracle_report(ctx), _read(ctx)):
        assert (report["status"], report["message"]) == ("DISABLED", "SQLAlchemy is not installed")
    assert server.log == []


# --- one read --------------------------------------------------------------------------------------------------------


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
def test_a_second_read_shows_what_changed_until_the_container_opens_again(clock: Any, driver: str) -> None:
    server = _server()
    ctx, _engine = _one(server, driver)
    first = _read(ctx)["dataSources"][0]
    assert server.log[:2] == ["SET TRANSACTION READ ONLY", readonly.ORACLE_SESSION]
    assert server.log[-1:] == ["ROLLBACK"]
    assert (first["containerName"], first["schemaName"], first["changes"]) == ("FREEPDB1", "APP", [])

    _counters(server, reads=1500, time=900000, waits=9, waited=450000)
    clock.ms = 20_000
    second = _read(ctx)["dataSources"][0]
    assert {change["metric"]: change["delta"] for change in second["changes"]} == {
        "session logical reads": "500",
        "DB time": "300000",
    }
    assert {(change["previousReadAt"], change["readAt"]) for change in second["changes"]} == {(10_000, 20_000)}
    assert [(wait["deltaWaits"], wait["deltaTimeWaitedMs"]) for wait in second["waitEvents"]] == [("4", 200.0)]

    _opened(server, "2026-12-10T12:30:00")
    clock.ms = 30_000
    reopened = _read(ctx)["dataSources"][0]
    assert reopened["changes"] == []
    assert reopened["status"] == "READ"


def test_a_complete_read_says_so(clock: Any, driver: str) -> None:
    ctx, _engine = _one(_server(), driver)
    report = _read(ctx)
    source = report["dataSources"][0]
    assert _shown(report) == {
        "status": "READ",
        "message": None,
        "sources": [("orders", "READ", None)],
        "diagnostics": [],
    }
    assert (report["readStartedAt"], report["readAt"], report["dataSourcesRead"]) == (10_000, 10_000, 1)
    assert (report["limitations"], report["truncated"]) == ([], False)
    assert (source["serverVersion"], source["serverBanner"][:20]) == ("23.26.0.0.0", "Oracle AI Database 2")
    assert len(source["sections"]) == 8


def test_waits_beyond_the_limit_are_compared_but_not_shown(clock: Any) -> None:
    server = _server()
    columns, _rows = server.answers[sql_objects.WAIT_EVENTS_CONTAINER]
    ctx, _engine = _one(server)
    ctx.settings = dataclasses.replace(ctx.settings, oracle_max_waits=1)
    server.answers[sql_objects.WAIT_EVENTS_CONTAINER] = columns, [("Commit", "a", 5, 0, 9), ("Commit", "b", 5, 0, 8)]
    _read(ctx)
    clock.ms = 20_000
    server.answers[sql_objects.WAIT_EVENTS_CONTAINER] = columns, [("Commit", "b", 7, 0, 9), ("Commit", "a", 5, 0, 9)]
    waits = _read(ctx)["dataSources"][0]["waitEvents"]
    assert [(wait["event"], wait["deltaWaits"]) for wait in waits] == [("b", "2")]


def test_a_cut_section_is_named_with_the_rows_it_kept() -> None:
    server = _server()
    columns, _rows = server.answers[sql_objects.WAIT_EVENTS_CONTAINER]
    server.answers[sql_objects.WAIT_EVENTS_CONTAINER] = columns, [("Commit", "a", 5, 0, 9), ("Commit", "b", 5, 0, 8)]
    ctx, _engine = _one(server)
    ctx.settings = dataclasses.replace(ctx.settings, oracle_max_waits=1)
    report = _read(ctx)
    assert (report["status"], report["message"], report["truncated"]) == (
        "PARTIAL",
        "Some evidence is incomplete; inspect section reasons and collection limits.",
        True,
    )
    assert report["limitations"] == ["orders: Waits retained 1 rows; additional rows were omitted by sharpit caps."]


def test_a_text_that_cannot_be_decoded_makes_the_read_partial(driver: str) -> None:
    server = _server()
    ctx, _engine = _one(server, driver)
    server.answers[SLOW] = undecodable("hunter2")
    report = _read(ctx)
    reasons = {section["id"]: section["reason"] for section in report["dataSources"][0]["sections"]}
    assert (report["status"], report["dataSources"][0]["status"]) == ("PARTIAL", "PARTIAL")
    assert reasons["vital-signs"] == queries.UNDECODED
    assert "hunter2" not in json.dumps(report)


IN_PART = "The driver could not decode a text in full; that value is unknown."


# measured on Oracle Database Free 23.26: SQL_TEXT ends after 1,000 bytes, inside a character too
def test_a_statement_cut_inside_a_character_costs_its_own_text_only(driver: str) -> None:
    server = _server()
    ctx, _engine = _one(server, driver)
    listed = sql_sessions.STATEMENTS_CONTAINER_FALLBACK.split("SELECT ", 1)[1].split(" FROM ", 1)[0]
    row = dict.fromkeys([*listed.split(", "), "sql_text"], 1)
    texts = {"first": "SELECT 'hunter2 né".encode()[:-1], "second": b"SELECT a FROM t"}
    server.answers[sql_sessions.STATEMENTS_SCHEMA_SCOPED] = (
        list(row),
        [tuple((row | {"sql_id": key, "sql_text": double.Text(raw)}).values()) for key, raw in texts.items()],
    )
    report = _read(ctx)
    source = report["dataSources"][0]
    shown = [(statement["sqlId"], statement["sqlText"], statement["executions"]) for statement in source["statements"]]
    assert shown == [("first", None, "1"), ("second", "SELECT a FROM t", "1")]
    assert {section["id"]: section["reason"] for section in source["sections"]}["statements"] == IN_PART
    assert "hunter2" not in json.dumps(report)


def test_a_new_exposure_applies_to_the_next_read_and_nothing_is_compared_across_it(clock: Any) -> None:
    ctx, _engine = _one(_server())
    _read(ctx)
    clock.ms = 20_000
    _expose(ctx, Exposure.METADATA_ONLY)
    hidden = _read(ctx)["dataSources"][0]
    assert (hidden["schemaName"], hidden["changes"]) == (MASK, [])
    clock.ms = 30_000
    assert len(_read(ctx)["dataSources"][0]["changes"]) == 2


def test_a_read_is_discarded_when_the_exposure_changes_meanwhile(clock: Any) -> None:
    server = _server()
    ctx, _engine = _one(server)
    server.slow = lambda: _expose(ctx, Exposure.METADATA_ONLY)
    discarded = _read(ctx)
    server.slow = lambda: None
    clock.ms = 20_000
    kept = oracle_report(ctx)
    after = _read(ctx)["dataSources"][0]
    assert (discarded["status"], discarded["message"]) == (
        "NOT_READ",
        "Exposure policy changed during collection; its result was discarded. Run a new read.",
    )
    assert discarded["dataSources"] == []
    assert kept == discarded
    assert after["changes"] == []


def test_switching_exposure_back_after_invalidation_keeps_cache_and_baselines_dropped(
    clock: Any, tmp_state_dir: Any
) -> None:
    from tests.conftest import SideEffectGuard  # noqa: PLC0415

    server = _server()
    ctx, _engine = _one(server)
    original = ctx.settings, ctx.masker
    assert _read(ctx)["status"] == "READ"

    guard = SideEffectGuard(tmp_state_dir)
    guard.block_network()
    try:
        _expose(ctx, Exposure.METADATA_ONLY)
        invalidated = oracle_report(ctx)
        ctx.settings, ctx.masker = original
        returned = oracle_report(ctx)
        guard.verify()
    finally:
        guard.unblock_network()
        guard.restore_runtime_state()

    assert (invalidated["status"], invalidated["message"]) == ("NOT_READ", service.POLICY_CHANGED)
    assert (returned["status"], returned["message"]) == ("NOT_READ", service.POLICY_CHANGED)
    assert returned["dataSources"] == []
    assert server.log.count(double.SET) == 1

    clock.ms = 20_000
    assert _read(ctx)["dataSources"][0]["changes"] == []


def test_a_read_is_discarded_when_exposure_changes_and_returns_meanwhile(clock: Any) -> None:
    server = _server()
    ctx, _engine = _one(server)
    original = ctx.settings, ctx.masker
    assert _read(ctx)["status"] == "READ"

    def bounce() -> None:
        _expose(ctx, Exposure.METADATA_ONLY)
        oracle_report(ctx)
        ctx.settings, ctx.masker = original

    clock.ms = 20_000
    server.slow = bounce
    discarded = _read(ctx)
    server.slow = lambda: None
    clock.ms = 30_000
    assert (discarded["status"], discarded["message"]) == ("NOT_READ", service.DISCARDED)
    assert oracle_report(ctx) == discarded
    assert _read(ctx)["dataSources"][0]["changes"] == []


def test_an_engine_that_is_gone_loses_its_counters(clock: Any) -> None:
    ctx, _engine = _one(_server())
    registry = ctx.capture.engine_registry
    _read(ctx)
    ctx.capture.engine_registry = FakeRegistry()  # type: ignore[assignment]
    gone = _read(ctx)
    ctx.capture.engine_registry = registry
    clock.ms = 20_000
    assert gone["status"] == "DISABLED"
    assert _read(ctx)["dataSources"][0]["changes"] == []


# --- which servers are read ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("banner", "reason"),
    [
        ("OceanBase Database 4.2.1 (Oracle Compatible Mode)", identity.NOT_ORACLE),
        ("Oracle Database 18c Enterprise Edition Release 18.0.0.0.0", identity.BEFORE_19C),
    ],
)
def test_a_server_that_is_not_supported_is_named_and_not_read(banner: str, reason: str) -> None:
    # ported: OracleInsightServiceTests.refusesManualCommitSkipsImpostorServersAndQuarantinesUnrestorableConnection
    server = _server()
    ctx, _engine = _one(server)
    server.answers[queries.VERSION_V_DOLLAR] = _row(banner=banner)
    assert _shown(_read(ctx)) == {
        "status": "DISABLED",
        "message": "No supported Oracle SQLAlchemy engine was found.",
        "sources": [],
        "diagnostics": [{"source": "orders", "level": "INFO", "message": reason}],
    }
    assert sql_vitals.PARAMETERS not in server.log


@pytest.mark.parametrize(
    ("options", "reason", "sent"),
    [
        ({"user": "SYS"}, readonly.ORACLE_ACCOUNT_REFUSED, [double.SET, readonly.ORACLE_SESSION, "ROLLBACK"]),
        ({"is_dba": "TRUE"}, readonly.ORACLE_ACCOUNT_REFUSED, [double.SET, readonly.ORACLE_SESSION, "ROLLBACK"]),
        ({"fail": {double.SET: ["ORA-00900"]}}, readonly.READ_ONLY_REFUSED, [double.SET, "ROLLBACK"]),
        ({"autocommit": True}, readonly.READ_ONLY_REFUSED, []),
    ],
    ids=["SYS", "SYSDBA", "no read-only transaction", "autocommit"],
)
def test_a_connection_that_is_not_read_only_is_not_read(
    options: dict[str, Any], reason: str, sent: list[str], driver: str
) -> None:
    server = _server(**options)
    ctx, _engine = _one(server, driver)
    assert _shown(_read(ctx)) == _failed(reason)
    assert server.log == sent


def test_another_database_is_skipped_without_a_connection() -> None:
    connects: list[int] = []
    other = SimpleNamespace(dialect=SimpleNamespace(name="sqlite", is_async=False), connect=lambda: connects.append(1))
    report = _read(_ctx(("files", other)))
    assert _shown(report) == {
        "status": "DISABLED",
        "message": "No supported Oracle SQLAlchemy engine was found.",
        "sources": [],
        "diagnostics": [
            {
                "source": "files",
                "level": "INFO",
                "message": "A non-Oracle SQLAlchemy engine was skipped without borrowing a connection.",
            }
        ],
    }
    assert connects == []


def test_an_engine_and_its_copy_with_options_are_read_once() -> None:
    server = _server()
    engine = double._engine(server)
    asyncio.run(_warm(server, engine))
    ctx = _ctx()
    registry = sqla.EngineRegistry(ctx.masker)
    for registered in (engine, engine, engine.execution_options(logging_token="copy")):
        registry.add(registered)
    ctx.capture.engine_registry = registry
    report = _read(ctx)
    assert len(registry.engines()) == 2
    assert (report["status"], len(report["dataSources"])) == ("READ", 1)
    assert server.log.count(double.SET) == 1


def test_a_copy_that_cannot_be_read_does_not_stand_for_its_engine() -> None:
    server = _server()
    engine = double._engine(server)
    asyncio.run(_warm(server, engine))
    ctx = _ctx(("copy", engine.execution_options(isolation_level="AUTOCOMMIT")), ("orders", engine))
    report = _read(ctx)
    assert [(source["name"], source["status"]) for source in report["dataSources"]] == [
        ("copy", "ERROR"),
        ("orders", "READ"),
    ]


@pytest.mark.parametrize(("count", "status", "cut"), [(32, "READ", False), (33, "PARTIAL", True)])
def test_at_most_32_engines_are_looked_at(count: int, status: str, cut: bool) -> None:
    server, extra_server = _server(), _server()
    engine, extra = double._engine(server), double._engine(extra_server)
    asyncio.run(_warm(server, engine))
    asyncio.run(_warm(extra_server, extra))
    engines = [*[engine] * 32, extra][:count]
    report = _read(_ctx(*((f"db{number}", each) for number, each in enumerate(engines))))
    limit = "Datasource collection is limited to 32 targets."
    assert (report["status"], report["truncated"]) == (status, cut)
    assert report["limitations"] == ([limit] if cut else [])
    assert report["diagnostics"] == []
    assert extra_server.log == []


def test_non_oracle_engines_do_not_consume_the_32_target_limit() -> None:
    server = _server()
    oracle_engine = double._engine(server)
    asyncio.run(_warm(server, oracle_engine))
    pg = SimpleNamespace(dialect=SimpleNamespace(name="postgresql", is_async=False))

    mixed = _read(_ctx(*((f"pg{i}", pg) for i in range(32)), ("orders", oracle_engine)))
    assert (mixed["status"], mixed["dataSourcesRead"], mixed["truncated"]) == ("READ", 1, False)
    assert [source["name"] for source in mixed["dataSources"]] == ["orders"]
    assert mixed["limitations"] == []
    assert len(mixed["diagnostics"]) == 32

    only_pg = _read(_ctx(*((f"pg{i}", pg) for i in range(33))))
    assert (only_pg["status"], only_pg["dataSources"], only_pg["limitations"]) == ("DISABLED", [], [])
    assert only_pg["truncated"] is False
    assert len(only_pg["diagnostics"]) == 33


# --- time ------------------------------------------------------------------------------------------------------------


def test_the_engines_after_the_budget_are_named_and_not_read(ticks: Any) -> None:
    first, second = _server(slow_on=LAST, slow=lambda: setattr(ticks, "s", 15.0)), _server()
    engines = [double._engine(server) for server in (first, second)]
    for server, engine in zip((first, second), engines, strict=True):
        asyncio.run(_warm(server, engine))
    ctx = _ctx(("orders", engines[0]), ("billing", engines[1]))
    report = _read(ctx)
    assert (report["status"], report["dataSourcesRead"]) == ("PARTIAL", 1)
    assert report["limitations"] == ["billing: not reached because collection stopped."]
    assert second.log == []


def test_a_read_whose_budget_ends_midway_keeps_what_it_read(ticks: Any) -> None:
    server = _server(slow=lambda: setattr(ticks, "s", 15.0))
    ctx, _engine = _one(server)
    report = _read(ctx)
    source = report["dataSources"][0]
    reasons = {section["id"]: section["reason"] for section in source["sections"]}
    assert (report["status"], source["status"]) == ("PARTIAL", "PARTIAL")
    assert reasons["settings"] is None
    assert "Time budget or statement timeout reached" in reasons["storage"]
    assert server.log[-2:] == [SLOW, "ROLLBACK"]


def test_a_budget_that_ends_before_the_first_section_is_an_error(ticks: Any) -> None:
    server = _server(slow_on=queries.VERSION_V_DOLLAR, slow=lambda: setattr(ticks, "s", 15.0))
    ctx, _engine = _one(server)
    assert _shown(_read(ctx)) == _failed("The read budget ran out while reading this datasource.")


def test_a_driver_that_does_not_return_ends_the_answer_and_keeps_the_flight(
    ticks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "READ_BUDGET", 0.8)
    monkeypatch.setattr(service, "STATEMENT_TIMEOUT", 0.05)
    monkeypatch.setattr(dbread, "WALL_MARGIN", 0.05)
    release = threading.Event()

    def slow() -> None:
        ticks.s = 1.0
        release.wait(20)

    server = _server(slow=slow)
    ctx, engine = _one(server)

    async def run() -> tuple[Any, bool, bool]:
        try:
            report = await read_oracle(ctx)
            busy = await _busy(ctx)
        finally:
            release.set()
        return report, busy, await _until(lambda: _free(ctx))

    report, busy, freed = asyncio.run(run())
    assert _shown(report) == _failed("The read budget ran out while reading this datasource.")
    assert busy is True
    assert freed is True
    assert (server.log[-1], engine.pool.checkedout()) == ("ROLLBACK", 0)


# --- one read at a time ----------------------------------------------------------------------------------------------


def test_a_second_read_is_refused_and_the_event_loop_keeps_running() -> None:
    release = threading.Event()
    reached, waited = threading.Event(), list[bool]()

    def slow() -> None:
        reached.set()
        waited.append(release.wait(10))

    ctx, _engine = _one(_server(slow=slow))

    async def run() -> tuple[bool, Any]:
        task = asyncio.create_task(read_oracle(ctx))
        await _until(reached.is_set)
        busy = await _busy(ctx)
        release.set()  # only a loop that runs while the driver waits gets here in time
        return busy, await task

    busy, report = asyncio.run(run())
    assert busy is True
    assert waited == [True]
    assert report["status"] == "READ"
    assert _free(ctx) is True


def test_a_cancelled_read_gives_the_lock_and_the_connection_back(driver: str) -> None:
    release, reached = threading.Event(), threading.Event()

    def slow() -> None:
        reached.set()
        if driver == "oracledb":
            release.wait(10)

    server = _server(slow=slow, pause=30)
    ctx, engine = _one(server, driver)

    async def run() -> tuple[bool, bool]:
        task = asyncio.create_task(read_oracle(ctx))
        await _until(reached.is_set)
        task.cancel()
        await asyncio.wait([task])
        release.set()
        return task.cancelled(), await _until(lambda: _free(ctx))

    cancelled, freed = asyncio.run(run())
    assert (cancelled, freed) == (True, True)
    after = server.log[server.log.index(SLOW) + 1 :]
    server.pause = 0
    assert after in ([], ["ROLLBACK"])  # nothing more is asked for a reader who left
    assert engine.pool.checkedout() == 0
    assert _read(ctx)["status"] == "READ"


def test_a_cancel_during_the_second_engine_leaves_the_first_baseline_unchanged(clock: Any) -> None:
    reached, release = threading.Event(), threading.Event()

    def block_second() -> None:
        reached.set()
        release.wait(10)

    first, second = _server(), _server()
    engines = [double._engine(server) for server in (first, second)]
    for server, engine in zip((first, second), engines, strict=True):
        asyncio.run(_warm(server, engine))
    ctx = _ctx(("orders", engines[0]), ("billing", engines[1]))

    assert _read(ctx)["status"] == "READ"

    _counters(first, reads=1500, time=900000, waits=9, waited=450000)
    _counters(second, reads=1500, time=900000, waits=9, waited=450000)
    second.slow = block_second
    clock.ms = 20_000

    async def cancel_on_second() -> tuple[bool, bool]:
        task = asyncio.create_task(read_oracle(ctx))
        await _until(reached.is_set)
        task.cancel()
        await asyncio.wait([task])
        release.set()
        return task.cancelled(), await _until(lambda: _free(ctx))

    cancelled, freed = asyncio.run(cancel_on_second())
    assert (cancelled, freed) == (True, True)

    second.slow = lambda: None
    _counters(first, reads=1800, time=1100000, waits=12, waited=600000)
    _counters(second, reads=1800, time=1100000, waits=12, waited=600000)
    clock.ms = 30_000
    after = {source["name"]: source for source in _read(ctx)["dataSources"]}
    first_changes = {
        change["metric"]: (change["delta"], change["previousReadAt"]) for change in after["orders"]["changes"]
    }
    assert first_changes == {"session logical reads": ("800", 10_000), "DB time": ("500000", 10_000)}
    assert [(wait["deltaWaits"], wait["deltaTimeWaitedMs"]) for wait in after["orders"]["waitEvents"]] == [("7", 350.0)]


# --- the application's pool ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "limits",
    [{"POOL_WAIT": 0.05}, {"READ_BUDGET": 0.05, "POOL_WAIT": 1.5}],
    ids=["wait", "budget"],
)
def test_a_full_pool_is_not_queued_for(limits: dict[str, float], driver: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in limits.items():
        monkeypatch.setattr(service, name, value)
    time = itertools.count()  # a look at the clock takes 10 ms, however busy the machine is
    monkeypatch.setattr(service, "_clock", lambda: next(time) / 100)
    server = _server()
    ctx, engine = _one(server, driver)

    async def run() -> tuple[Any, bool, int]:
        loop = asyncio.get_running_loop()
        held = await engine.connect() if driver == "oracledb_async" else engine.connect()
        started = loop.time()
        report = await read_oracle(ctx)
        took = loop.time() - started
        closed = held.close()
        if closed is not None:
            await closed
        return report, took < 5, engine.pool.checkedout()

    report, quick, checked_out = asyncio.run(run())
    assert _shown(report) == _failed(POOL_FULL)
    assert quick is True
    assert double.SET not in server.log
    assert checked_out == 0


def test_a_full_pool_with_copies_waits_once_and_reaches_the_next_engine(
    ticks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = 0
    real_sleep = asyncio.sleep

    async def step(_delay: float) -> None:
        nonlocal waits
        waits += 1
        ticks.s += service.POOL_WAIT
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", step)
    first, second = _server(), _server()
    busy, other = double._engine(first), double._engine(second)
    for server, engine in ((first, busy), (second, other)):
        asyncio.run(_warm(server, engine))
    ctx = _ctx(
        ("orders", busy),
        ("orders_a", busy.execution_options(logging_token="a")),
        ("orders_b", busy.execution_options(logging_token="b")),
        ("billing", other),
    )
    with busy.connect():
        report = _read(ctx)
    assert waits == 1
    assert (report["status"], report["dataSourcesRead"]) == ("PARTIAL", 1)
    assert _shown(report)["sources"] == [("orders", "ERROR", POOL_FULL), ("billing", "READ", None)]
    assert report["limitations"] == []


def test_a_connection_that_becomes_free_in_time_is_used() -> None:
    server = _server()
    ctx, engine = _one(server)

    async def run() -> Any:
        held = engine.connect()
        asyncio.get_running_loop().call_later(0.05, held.close)
        return await read_oracle(ctx)

    assert asyncio.run(run())["status"] == "READ"


def _hide_the_full_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the service's own look finds a free connection, as when the application takes the last one just after it."""
    seen = {**vars(sqla), "maximum_pool_size": lambda _pool: None}
    monkeypatch.setattr(service, "sqla", SimpleNamespace(**seen))


def test_the_pools_own_timeout_has_the_same_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """The application takes the last connection between the look at the pool and the checkout."""
    server = _server()
    ctx, engine = _one(server, pool_timeout=0.01)
    _hide_the_full_pool(monkeypatch)
    with engine.connect():
        report = _read(ctx)
    assert report["dataSources"][0]["message"] == POOL_FULL


def test_the_wall_timeout_without_a_connection_names_both_possible_causes(
    ticks: Any, driver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "READ_BUDGET", 0.5)
    monkeypatch.setattr(service, "STATEMENT_TIMEOUT", 0.05)
    monkeypatch.setattr(dbread, "WALL_MARGIN", 0.05)
    _hide_the_full_pool(monkeypatch)
    server = _server()
    ctx, engine = _one(server, driver, pool_timeout=10.0)
    sync = getattr(engine, "sync_engine", engine)

    async def run() -> tuple[Any, bool]:
        held = await engine.connect() if driver == "oracledb_async" else engine.connect()
        original_connect = sync.pool.connect

        def slow_connect(*args: Any, **kwargs: Any) -> Any:
            ticks.s = 1.0
            return original_connect(*args, **kwargs)

        monkeypatch.setattr(sync.pool, "connect", slow_connect)
        try:
            report = await read_oracle(ctx)
        finally:
            closed = held.close()
            if closed is not None:
                await closed
        return report, await _until(lambda: _free(ctx))

    report, freed = asyncio.run(run())
    assert freed is True
    assert _shown(report) == _failed(NO_CONNECTION)
    assert engine.pool.checkedout() == 0


def test_a_cancelled_request_during_the_pool_check_releases_the_flight(
    driver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sleep = asyncio.sleep
    server = _server(timeout=9000)
    ctx, engine = _one(server, driver)

    async def run() -> tuple[bool, bool]:
        waiting = asyncio.Event()

        async def wait_in_check(delay: float) -> None:
            if delay == service._POOL_POLL:
                waiting.set()
                await real_sleep(10)
            else:
                await real_sleep(delay)

        monkeypatch.setattr(service.asyncio, "sleep", wait_in_check)
        held = await engine.connect() if driver == "oracledb_async" else engine.connect()
        try:
            task = asyncio.create_task(read_oracle(ctx))
            await waiting.wait()
            task.cancel()
            await asyncio.wait([task])
            return task.cancelled(), _free(ctx)
        finally:
            closed = held.close()
            if closed is not None:
                await closed

    cancelled, freed = asyncio.run(run())
    pooled = [connection for connection in server.connections if not connection.closed]
    assert (cancelled, freed) == (True, True)
    assert server.log == []
    assert engine.pool.checkedout() == 0
    assert [(connection.transaction, connection.call_timeout) for connection in pooled] == [("", 9000)]
    assert _read(ctx)["status"] == "READ"


def test_a_cancelled_request_during_the_checkout_releases_the_flight_and_connection(
    driver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hide_the_full_pool(monkeypatch)
    server = _server(timeout=9000)
    ctx, engine = _one(server, driver, pool_timeout=10.0)
    sync = getattr(engine, "sync_engine", engine)

    async def run() -> tuple[bool, bool, bool]:
        held = await engine.connect() if driver == "oracledb_async" else engine.connect()
        entered = threading.Event()
        original_connect = sync.pool.connect

        def tracked_connect(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            return original_connect(*args, **kwargs)

        monkeypatch.setattr(sync.pool, "connect", tracked_connect)
        try:
            task = asyncio.create_task(read_oracle(ctx))
            assert await _until(entered.is_set)
            await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.wait([task])
            busy = await _busy(ctx) if driver == "oracledb" else not _free(ctx)
        finally:
            closed = held.close()
            if closed is not None:
                await closed
        return task.cancelled(), busy, await _until(lambda: _free(ctx))

    cancelled, busy, freed = asyncio.run(run())
    pooled = [connection for connection in server.connections if not connection.closed]
    assert (cancelled, busy, freed) == (True, driver == "oracledb", True)
    assert server.log == ([double.SET, readonly.ORACLE_SESSION, "ROLLBACK"] if driver == "oracledb" else [])
    assert engine.pool.checkedout() == 0
    assert [(connection.transaction, connection.call_timeout) for connection in pooled] == [("", 9000)]
    assert _read(ctx)["status"] == "READ"


@pytest.mark.parametrize(
    ("faults", "saved", "during"),
    [
        ({}, 0, 5000),
        ({SLOW: ["ORA-00942"]}, 9000, 5000),
        ({SLOW: ["DPY-4024"]}, 1234, 1234),
        ({SLOW: ["DPY-4011"]}, 1234, 1234),
        ({queries.SESSION_CONTEXT: ["ORA-01013"]}, 9000, 5000),
    ],
    ids=["complete", "denied", "timeout", "lost", "timeout at the start"],
)
def test_the_connection_goes_back_as_it_came(
    faults: dict[str, list[str]], saved: int, during: int, driver: str
) -> None:
    server = _server(timeout=saved, fail=faults, slow_on=queries.VERSION_V_DOLLAR)
    ctx, engine = _one(server, driver)
    limits: list[int] = []
    server.slow = lambda: limits.append(server.connections[-1].call_timeout)
    _read(ctx)
    pooled = [connection for connection in server.connections if not connection.closed]
    assert limits == [during]
    assert engine.pool.checkedout() == 0
    assert [connection.transaction for connection in pooled] == [""] * len(pooled)
    assert [connection.call_timeout for connection in pooled] == [saved] * len(pooled)
    lost = "DPY-4011" in faults.get(SLOW, [])  # there is nothing left to roll back: the server ends that session
    assert len(pooled) == (0 if lost else 1)
    ended = [] if lost else ["ROLLBACK"]
    assert [sql for sql in server.log if not sql.startswith("/* sharpit:oracle */ SELECT")] == [double.SET, *ended]


def test_a_connection_lost_midway_keeps_what_was_read() -> None:
    server = _server(fail={SLOW: ["DPY-4011"]})
    ctx, _engine = _one(server)
    report = _read(ctx)
    source = report["dataSources"][0]
    sections = {section["id"]: section["status"] for section in source["sections"]}
    assert (report["status"], source["status"]) == ("PARTIAL", "PARTIAL")
    assert (sections["settings"], sections["storage"]) == ("AVAILABLE", "SKIPPED")


def test_a_connection_that_cannot_be_put_back_is_discarded_and_named(clock: Any, driver: str) -> None:
    server = _server()
    ctx, engine = _one(server, driver)
    _read(ctx)
    clock.ms = 20_000
    server.fail["ROLLBACK"] = ["ORA-00600"]
    report = _read(ctx)
    source = report["dataSources"][0]
    message = "Session restoration failed; the connection was discarded."
    assert _shown(report) == {
        **_failed(message),
        "diagnostics": [{"source": "orders", "level": "ERROR", "message": message}],
    }
    assert (len(source["sections"]), source["changes"]) == (8, [])
    assert engine.pool.checkedout() == 0


def test_a_refused_connection_that_cannot_be_put_back_is_discarded_too(driver: str) -> None:
    server = _server(user="SYS", fail={"ROLLBACK": ["ORA-00600"]})
    ctx, engine = _one(server, driver)
    assert _shown(_read(ctx)) == _failed(UNREAD)
    assert engine.pool.checkedout() == 0
    assert [connection for connection in server.connections if not connection.closed] == []


# --- what a failure says ---------------------------------------------------------------------------------------------


def _refuse(error: BaseException) -> Callable[[], Any]:
    def connect() -> Any:
        raise error

    return connect


WITHHELD = "Collection failed; driver/error text is withheld for safety."
UNREAD = "Could not read datasource metadata on this server. Raw driver error text and SQL are withheld."


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (double._ora("ORA-01017"), UNREAD),
        (double._ora("DPY-4011"), queries.CONNECTION_LOST),
        (RuntimeError("scott/tiger@db.internal"), WITHHELD),
        (TimeoutError("scott/tiger@db.internal"), WITHHELD),
    ],
    ids=["login", "lost", "defect", "timeout of a socket"],
)
def test_one_engine_that_fails_does_not_hide_another_and_says_nothing_of_the_error(
    error: Exception, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = _server()
    good = double._engine(server)
    asyncio.run(_warm(server, good))
    bad = double._engine(_server(), creator=_refuse(error))
    report = _read(_ctx(("billing", bad), ("orders", good)))
    assert (report["status"], report["dataSourcesRead"]) == ("PARTIAL", 1)
    assert _shown(report)["sources"] == [("billing", "ERROR", message), ("orders", "READ", None)]
    assert [secret for secret in SECRETS if secret in json.dumps(report) + caplog.text] == []


@pytest.mark.parametrize(
    ("sql", "answer", "message"),
    [
        (queries.SESSION_CONTEXT, (["sid"], []), identity.NO_SESSION),
        (queries.VERSION_V_DOLLAR, undecodable("hunter2"), queries.UNDECODED),
        (queries.VERSION_V_DOLLAR, (["banner"], [(double.Text(b"Oracle Database 26ai hunter2 \xc3"),)]), IN_PART),
        (queries.VERSION_V_DOLLAR, (["scott"], [("tiger",)]), WITHHELD),
        (queries.VERSION_V_DOLLAR, LookupError("unknown encoding: hunter2"), WITHHELD),
        (queries.VERSION_V_DOLLAR, LookupError(identity.NO_SESSION), WITHHELD),
        (queries.VERSION_V_DOLLAR, RuntimeError(queries.UNDECODED), WITHHELD),
        (sql_sessions.SESSIONS, (["scott"], [("tiger",)]), WITHHELD),
    ],
    ids=[
        "no session",
        "not decoded",
        "not decoded in full",
        "missing column",
        "unknown encoding",
        "foreign lookup error with known text",
        "foreign runtime error with known text",
        "defect in a collector",
    ],
)
def test_a_server_that_answers_something_else_has_a_fixed_reason(sql: str, answer: Any, message: str) -> None:
    server = _server()
    ctx, engine = _one(server)
    server.answers[sql] = answer
    report = _read(ctx)
    source = report["dataSources"][0]
    assert (source["status"], source["message"]) == ("ERROR", message)
    assert [secret for secret in SECRETS if secret in json.dumps(report)] == []
    assert engine.pool.checkedout() == 0
