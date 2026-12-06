"""Whether this context records SQL at all (BootUI ``SqlCapture.of`` + ``SqlTraceRecorder.hasWrappedDataSource``,
v2.3.0): one per-context fact, read by the insights (the SQL Trace panel keeps release's availability: a deviation row).

BootUI's fact is known at WRAP time (a DataSource is registered): the SQLAlchemy analogue is an engine registered with
the context; any source also counts once one of its statements was routed to the context (write-once)."""

from __future__ import annotations

import gc
import sqlite3
import sys
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.collectors.insights import sqlcapture
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.sources import dispatch
from sharpit.fastapi.capture import HOOK_SQLA_LISTENERS, HOOK_SQLITE_LISTENERS

pytestmark = pytest.mark.needs_sqlalchemy
NOT_RECORDED = sqlcapture.NOT_RECORDED
_HTTP = {"source": "http", "requestId": "r1", "status": 200, "route": "GET /a", "routeTemplate": "/a"}
UNSUPPORTED = "SQLAlchemy 1.4.0 is imported, but sharpit needs 2.0 or later"
SQLA_SUSPENDED = "SQL capture is suspended for SQLAlchemy (its hook is detached), so its statements are not counted."


@pytest.fixture
def handles() -> Iterator[list[Any]]:
    opened: list[Any] = []
    yield opened
    for handle in opened:
        handle.uninstall_capture()


@pytest.fixture
def no_sqlalchemy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)  # the application never imports SQLAlchemy


def _install(handles: list[Any], detach: bool = True, **options: Any) -> Any:
    if detach:
        sqla.detach_all()
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, **options)
    handles.append(handle)
    return handle.context


def _engine() -> sa.Engine:
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(sa.text("create table t (n int)"))
    return engine


def _raw_sqlite() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("select 1").fetchall()
    conn.close()


def _dml_check(ctx: Any) -> dict[str, Any]:
    journal = ctx.capture.journal
    for i in range(3):
        assert journal.offer({**_HTTP, "requestId": f"r{i}"})
    return next(c for c in insights_service(ctx).report()["checks"] if c["kind"] == "safe-method-dml")


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded (SqlCapture.of(recorder, true, false))
# finding 1: no SQLAlchemy and no sqlite3 use is NOT_RECORDED; release answered EVALUATED over nothing
def test_an_app_with_no_database_at_all_reads_not_recorded(handles: list[Any], no_sqlalchemy: None) -> None:
    ctx = _install(handles)
    check = _dml_check(ctx)
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == NOT_RECORDED


# finding 2: SQLAlchemy imported, no engine attached, no DB
def test_sqlalchemy_imported_with_no_engine_reads_not_recorded(handles: list[Any]) -> None:
    ctx = _install(handles, sql_trace_sqlite3_enabled=False)
    check = _dml_check(ctx)
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == NOT_RECORDED


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded (SqlCapture.of(wrapped, true, false))
# ported: SqlTraceRecorderTests.tracksWrappedDataSourceNames
# the wrap-time fact: an engine attached to THIS context is a recorded database before its first statement
def test_an_attached_engine_is_recorded_before_any_statement(handles: list[Any]) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    capture = sqlcapture.for_context(ctx)
    assert capture.recorded
    assert capture.reason is None


# finding 6 (audit): an engine no discovery panel registered still records statements here: the fact follows them
def test_statements_of_an_engine_no_panel_discovered_make_this_context_recorded(handles: list[Any]) -> None:
    engine = _engine()
    off = {panel: {"enabled": False} for panel in sqla.DISCOVERY_PANELS}
    ctx = _install(handles, sql_trace_sqlite3_enabled=False, panels=off)
    assert not sqlcapture.for_context(ctx).recorded  # control: nothing registered, nothing routed yet
    with engine.begin() as conn:
        conn.execute(sa.text("update t set n = 1"))
    assert ctx.capture.sql_trace.rows()
    assert sqlcapture.for_context(ctx).recorded


# finding 7: an idle raw-sqlite3 app is not recorded until its first statement reaches this context
def test_an_idle_raw_sqlite_app_reads_not_recorded_until_the_first_statement(
    handles: list[Any], no_sqlalchemy: None
) -> None:
    ctx = _install(handles)
    assert sqlcapture.for_context(ctx).reason == NOT_RECORDED
    _raw_sqlite()
    assert sqlcapture.for_context(ctx).recorded


# finding 5: raw sqlite3 outside any request reaches no context when two are installed; neither is recorded
def test_a_raw_sqlite_statement_no_context_received_leaves_both_not_recorded(
    handles: list[Any], no_sqlalchemy: None
) -> None:
    first, second = _install(handles), _install(handles, detach=False)
    _raw_sqlite()
    assert sqlcapture.for_context(first).reason == NOT_RECORDED
    assert sqlcapture.for_context(second).reason == NOT_RECORDED


def test_the_raw_sqlite_fact_does_not_move_the_application_family_evidence(
    handles: list[Any], no_sqlalchemy: None
) -> None:
    ctx = _install(handles)
    _raw_sqlite()
    assert ctx.capture.raw_sqlite_seen  # application_family still reads it; the recorded fact is its own field
    assert "sqlite3" in ctx.capture.sql_delivered


def _both_used(handles: list[Any]) -> Any:
    ctx = _install(handles, engines=[_engine()])
    _raw_sqlite()
    assert sqlcapture.for_context(ctx).reason is None
    return ctx


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded
# (SqlCapture.of(wrapped, true, true): recordedExcept)
# finding 3: one hook detached, the other still recording: recorded, naming what is missed
def test_the_sqlalchemy_hook_suspended_is_recorded_except_sqlalchemy(handles: list[Any]) -> None:
    ctx = _both_used(handles)
    ctx.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    capture = sqlcapture.for_context(ctx)
    assert capture.recorded
    assert "SQLAlchemy" in str(capture.reason)


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded
# (SqlCapture.of(wrapped, true, true): recordedExcept)
# finding 4: only the sqlite3 hook suspended
def test_the_sqlite_hook_suspended_is_recorded_except_sqlite3(handles: list[Any]) -> None:
    ctx = _both_used(handles)
    ctx.capture.wiring.suspend_hook(HOOK_SQLITE_LISTENERS)
    capture = sqlcapture.for_context(ctx)
    assert capture.recorded
    assert "sqlite3" in str(capture.reason)


# finding 8: report-time state, not window-time: events were recorded, then both hooks are detached
def test_both_hooks_suspended_after_events_is_not_recorded_with_a_check_unavailable(handles: list[Any]) -> None:
    ctx = _both_used(handles)
    ctx.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    ctx.capture.wiring.suspend_hook(HOOK_SQLITE_LISTENERS)
    assert not sqlcapture.for_context(ctx).recorded
    assert _dml_check(ctx)["status"] == "UNAVAILABLE"


def test_a_partly_suspended_capture_keeps_the_caveat_on_a_check_that_reads_sql(handles: list[Any]) -> None:
    ctx = _both_used(handles)
    ctx.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    check = _dml_check(ctx)
    assert check["status"] == "INSUFFICIENT"  # evaluated (no GET ran SQL), not UNAVAILABLE
    assert SQLA_SUSPENDED in str(check["reason"])


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded
# (SqlCapture.of(wrapped, true, true): recordedExcept R2DBC_NOT_RECORDED)
# finding 9: SQLAlchemy older than 2.0 beside raw sqlite3: what is missed is said, and it is not "neither is in use"
def test_an_unsupported_sqlalchemy_beside_sqlite3_names_the_version_it_cannot_record(
    handles: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sa, "__version__", "1.4.0")
    ctx = _install(handles)
    _raw_sqlite()
    capture = sqlcapture.for_context(ctx)
    assert capture.recorded
    assert UNSUPPORTED in str(capture.reason)


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded
# (SqlCapture.of(unwrapped, true, true): R2DBC_ONLY)
def test_an_unsupported_sqlalchemy_and_no_sqlite3_is_not_recorded_and_names_the_version(
    handles: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sa, "__version__", "1.4.0")
    ctx = _install(handles)
    capture = sqlcapture.for_context(ctx)
    assert not capture.recorded
    assert UNSUPPORTED in str(capture.reason)


# finding 10: the sql-trace panel off with the flag on does not blame the flag, and composes with the panel's own text
def test_the_panel_off_with_the_flag_on_does_not_name_the_flag(handles: list[Any]) -> None:
    ctx = _install(handles, panels={"sql-trace": {"enabled": False}})
    capture = sqlcapture.for_context(ctx)
    assert not capture.recorded
    assert "SHARPIT_SQL_TRACE_ENABLED" not in str(capture.reason)
    assert "sql-trace panel" in str(capture.reason)


def test_the_flag_off_still_names_the_flag(handles: list[Any]) -> None:
    ctx = _install(handles, sql_trace_enabled=False)
    assert "SHARPIT_SQL_TRACE_ENABLED=false" in str(sqlcapture.for_context(ctx).reason)


def test_a_not_recorded_capture_cannot_carry_a_limitation() -> None:
    with pytest.raises(ValueError, match="no limitation"):
        sqlcapture.SqlCapture(not_recorded_reason="x", limitation="y")


# review: the engine registry holds engines weakly; "a database is in use" is known once and does not flip on GC
def test_a_disposed_engine_leaves_the_context_recorded(handles: list[Any]) -> None:
    ctx = _install(handles, sql_trace_sqlite3_enabled=False)
    engine = _engine()
    ctx.capture.engine_registry.add(engine)
    assert sqlcapture.for_context(ctx).recorded
    del engine
    gc.collect()
    assert not ctx.capture.engine_registry.has_engines()  # the engine is really gone
    assert sqlcapture.for_context(ctx).recorded


# code-review (#185, finding 2): a connection opened before the install records rows here; the fact follows them
def test_a_connection_opened_before_the_install_makes_the_context_recorded(handles: list[Any]) -> None:
    engine = _engine()
    with engine.connect() as conn:  # engine_connect fired before any context existed
        ctx = _install(handles, sql_trace_sqlite3_enabled=False)
        conn.execute(sa.text("update t set n = 1"))
        assert ctx.capture.sql_trace.rows()
        assert sqlcapture.for_context(ctx).recorded


# code-review (#185, finding 4): a paused recorder whose journal takes no sql still has its database in use
def test_a_paused_capture_still_learns_its_database_is_in_use(handles: list[Any], no_sqlalchemy: None) -> None:
    ctx = _install(handles, runtime_journal_sources=("http",))
    ctx.capture.sql_trace.set_recording(False)
    _raw_sqlite()
    assert sqlcapture.for_context(ctx).recorded


# code-review (#185, finding 6): the only database's hook detached, the other source unused: not "its hooks"
def test_the_only_used_source_suspended_names_every_used_hook_not_both(handles: list[Any]) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    ctx.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    capture = sqlcapture.for_context(ctx)
    assert not capture.recorded
    assert capture.reason == sqla.SUSPENDED_ALL
    assert "hooks are detached" not in str(capture.reason)


def test_a_failed_sqlalchemy_listener_attach_with_an_engine_registered_reads_not_recorded(
    handles: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _engine()

    def fail_listen(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated listener failure")

    monkeypatch.setattr(sa.event, "listen", fail_listen)
    ctx = _install(handles, engines=[engine], sql_trace_sqlite3_enabled=False)
    capture = sqlcapture.for_context(ctx)

    assert not capture.recorded
    assert capture.reason == NOT_RECORDED
    assert _dml_check(ctx)["status"] == "UNAVAILABLE"


def test_a_failed_listener_attach_rolls_back_partial_listeners_and_routing(
    handles: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_listen = sa.event.listen

    def fail_on_after(target: object, identifier: str, fn: object, *args: object, **kwargs: object) -> None:
        if identifier == "after_cursor_execute":
            raise RuntimeError("simulated partial attach failure")
        real_listen(target, identifier, fn, *args, **kwargs)

    monkeypatch.setattr(sa.event, "listen", fail_on_after)
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)

    assert not sqla.following_statements(ctx)
    assert sqla.routed(ctx) == (False, False)
    assert not any(sqla.attached().values())


def test_a_failed_sqlalchemy_listener_attach_preserves_prior_sqlite_routing(
    handles: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _install(handles, sql_trace_sqlite3_enabled=False)
    sqla.detach_all()
    dispatch.add_context(ctx)
    assert dispatch.routes_context(ctx)

    def fail_listen(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated listener failure")

    monkeypatch.setattr(sa.event, "listen", fail_listen)

    with pytest.raises(RuntimeError, match="simulated listener failure"):
        sqla.add(ctx, statements=True, discovery=False)

    assert dispatch.routes_context(ctx)


def _offer_request(ctx: Any, request_id: str, route: str, *children: dict[str, Any]) -> None:
    journal = ctx.capture.journal
    for child in children:
        assert journal.offer({**child, "requestId": request_id})
    assert journal.offer(
        {
            "source": "http",
            "requestId": request_id,
            "status": 200,
            "method": "GET",
            "route": f"GET {route}",
            "routeTemplate": route,
        }
    )


def _sql_event(sql: str, provenance: str, completed_ns: int = 100) -> dict[str, Any]:
    return {
        "source": "sql",
        "sql": sql,
        "provenance": provenance,
        "completedNanos": completed_ns,
        "durationNanos": 0,
        "batchSize": 1 if provenance == "EXECUTION" else 0,
        "failed": False,
    }


def _connection_event(data_source: str | None, statements: int, checkout_ns: int = 0) -> dict[str, Any]:
    return {
        "source": "connection",
        "dataSource": data_source,
        "statements": statements,
        "checkoutNanos": checkout_ns,
        "durationNanos": 1_000,
    }


def _report_checks(ctx: Any, sql_capture: Any = None) -> dict[str, dict[str, Any]]:
    service = (
        insights_service(ctx) if sql_capture is None else InsightsService(ctx.capture.journal, sql_capture=sql_capture)
    )
    return {check["kind"]: check for check in service.report()["checks"]}


# ported: RuntimeInsightsCaptureCounterTests.nonExecutionSqlDoesNotMakeExecutionOrConnectionAbsenceEligible
@pytest.mark.parametrize("provenance", ["PREPARATION", "UNKNOWN"])
def test_non_execution_sql_does_not_make_execution_or_connection_absence_eligible(
    handles: list[Any], provenance: str
) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    children = [
        _sql_event("select * from orders" if i == 0 else "select * from lines where order_id = ?", provenance, 100 + i)
        for i in range(7)
    ]
    _offer_request(ctx, "r1", "/orders", *children)

    checks = _report_checks(ctx)
    repeated = checks["repeated-selects"]
    connections = checks["connections-per-request"]
    assert repeated["eligibleRequests"] == 0
    assert connections["eligibleRequests"] == 0
    assert repeated["status"] != "EVALUATED"
    assert connections["status"] != "EVALUATED"
    assert (
        "1 requests or executions had no observed SQL execution or zero-statement connection in a qualified "
        "execution-only feeder scope; preparation and unknown SQL do not prove execution absence."
    ) in str(repeated["reason"])
    assert "7 preparation or unknown SQL events are not execution evidence." in str(repeated["reason"])
    assert (
        "1 requests or executions had no observed logical connection; SQL execution capture alone does not "
        "establish connection absence."
    ) in str(connections["reason"])


# ported: RuntimeInsightsCaptureCounterTests.unknownStatementsQualifyButNeverEraseKnownRepeatedExecutions
def test_unknown_statements_qualify_but_never_erase_known_repeated_executions(handles: list[Any]) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    for index in range(3):
        children = [
            _sql_event(
                "select * from orders" if i == 0 else "select * from lines where order_id = ?",
                "EXECUTION",
                100 + i,
            )
            for i in range(7)
        ] + [_sql_event("select * from orders", "UNKNOWN", 200 + i) for i in range(7)]
        _offer_request(ctx, f"r{index + 1}", "/mixed", *children)

    report = insights_service(ctx).report()
    repeated_check = next(c for c in report["checks"] if c["kind"] == "repeated-selects")
    assert "21 preparation or unknown SQL events are not execution evidence." in str(repeated_check["reason"])
    rows = [row for row in report["observations"] if row["kind"] == "repeated-selects"]
    assert len(rows) == 1
    assert rows[0]["affected"] == 3
    assert rows[0]["eligible"] == 3
    assert "Preparation-only or unknown SQL in these requests is not counted as executions." in rows[0]["limitations"]


# ported: RuntimeInsightsCaptureCounterTests.zeroStatementConnectionsQualifyOnlyTheirDeclaredScopeAndChangesRefreshWithoutNewEvents  # noqa: E501
def test_zero_statement_connections_qualify_only_named_sources_and_unknown_counts_stay_unqualified(
    handles: list[Any],
) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    _offer_request(ctx, "r1", "/zero", _connection_event("db", 0))
    _offer_request(ctx, "r2", "/unobserved")
    _offer_request(ctx, "r3", "/unknown-source", _connection_event(None, 0))
    _offer_request(ctx, "r4", "/unknown-statements", _connection_event("db", -1))

    recorded = True
    checks = _report_checks(
        ctx,
        lambda: sqlcapture.for_context(ctx) if recorded else sqlcapture.SqlCapture.not_recorded(NOT_RECORDED),
    )
    assert checks["repeated-selects"]["eligibleRequests"] == 1
    assert checks["connections-per-request"]["eligibleRequests"] == 2
    assert (
        "3 requests or executions had no observed SQL execution or zero-statement connection in a qualified "
        "execution-only feeder scope; preparation and unknown SQL do not prove execution absence."
    ) in str(checks["repeated-selects"]["reason"])
    assert (
        "2 requests or executions had no observed logical connection; SQL execution capture alone does not "
        "establish connection absence."
    ) in str(checks["connections-per-request"]["reason"])

    retained = ctx.capture.journal.status()["retainedEvents"]
    recorded = False
    assert ctx.capture.journal.status()["retainedEvents"] == retained
    after = _report_checks(
        ctx,
        lambda: sqlcapture.for_context(ctx) if recorded else sqlcapture.SqlCapture.not_recorded(NOT_RECORDED),
    )
    assert after["repeated-selects"]["status"] == "UNAVAILABLE"
    assert after["repeated-selects"]["eligibleRequests"] == 0
    assert after["connections-per-request"]["eligibleRequests"] == 2
    assert "Retained SQL and connection evidence is still counted; missing work is not assessed." in str(
        after["connections-per-request"]["reason"]
    )


def test_zero_statement_connection_is_not_eligible_when_recorded_sql_scope_is_incomplete(
    handles: list[Any],
) -> None:
    ctx = _install(handles, engines=[_engine()], sql_trace_sqlite3_enabled=False)
    _offer_request(ctx, "r1", "/zero", _connection_event("db", 0))
    checks = _report_checks(ctx, lambda: sqlcapture.SqlCapture.recorded_except("partial SQL capture"))
    assert checks["repeated-selects"]["status"] != "UNAVAILABLE"
    assert checks["repeated-selects"]["eligibleRequests"] == 0
    assert "1 requests or executions had no observed SQL execution or zero-statement connection" in str(
        checks["repeated-selects"]["reason"]
    )
