"""SQL capture state in the runtime insights: RuntimeInsightsService.java:975-1008 (v2.3.0) with SqlCapture.DISABLED.
The flag off, or the sql-trace panel off, is not a panel being unavailable: a check that needs SQL is UNAVAILABLE and an
optional SQL read is a caveat. Whether a database is in use at all is tested in test_insights_sqlrecorded.py."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.engine.insights.test_insights_k1 import Run

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.insights import snapshot as snapshot_module
from sharpit.engine.collectors.insights.finding import Evaluation
from sharpit.engine.collectors.insights.kinds import repeated_selects
from sharpit.engine.collectors.insights.requests import project_requests
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.collectors.insights.sqlcapture import PANEL_OFF, SqlCapture

SQL_OFF = "SQL capture is disabled (SHARPIT_SQL_TRACE_ENABLED=false), so no statement is recorded."
CAVEAT = f"{SQL_OFF} Retained SQL and connection evidence is still counted; missing work is not assessed."
_HTTP = {"source": "http", "requestId": "r1", "status": 200, "route": "GET /a", "routeTemplate": "/a"}
_SQL = {"source": "sql", "sql": "select ?", "requestId": "r1"}


@pytest.fixture
def handles() -> Iterator[list[Any]]:
    opened: list[Any] = []
    yield opened
    for handle in opened:
        handle.uninstall_capture()


def _report(handles: list[Any], events: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, **options)
    handles.append(handle)
    for event in events:
        assert handle.context.capture.journal.offer(event)
    return insights_service(handle.context).report()


def _check(report: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(c for c in report["checks"] if c["kind"] == kind)


# ported: RuntimeInsightsServiceTests.checksThatReadSqlAreUnavailableWhereThisApplicationsSqlIsNotRecorded
# ported: RuntimeInsightsControllerTests.sqlChecksAreUnavailableOnSpringMvcAndWebFluxWhenNoDataSourceIsTraced (disabled)
def test_a_required_sql_check_with_sql_capture_off_is_unavailable_with_the_capture_reason(handles: list[Any]) -> None:
    check = _check(_report(handles, [_SQL], sql_trace_enabled=False), "safe-method-dml")
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == SQL_OFF


# ported: RuntimeInsightsServiceTests.sqlCaptureNamesWhyStatementsAreNotRecorded (SqlCapture.of(disabled, true, false))
def test_an_optional_sql_read_with_sql_capture_off_is_a_caveat_with_the_not_counted_suffix(handles: list[Any]) -> None:
    check = _check(_report(handles, [_HTTP, _SQL], sql_trace_enabled=False), "route-time-breakdown")
    assert check["status"] != "UNAVAILABLE"
    assert CAVEAT in str(check["reason"])


# ported: RuntimeInsightsService.java:975-980 (a disabled panel is reported before the capture state)
def test_the_disabled_panel_wins_over_the_capture_reason(handles: list[Any]) -> None:
    report = _report(handles, [_SQL], sql_trace_enabled=False, panels={"sql-trace": {"enabled": False}})
    check = _check(report, "safe-method-dml")
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == "The sql-trace panel, whose evidence this reads, is disabled."


# ported: BootUiAutoConfiguration.bootUiSqlTraceRecorder (v2.3.0:803): enabled = sqlTrace.isEnabled() && panel enabled
def test_the_sql_trace_panel_off_with_the_flag_on_is_sql_capture_disabled(handles: list[Any]) -> None:
    report = _report(handles, [_HTTP, _SQL], panels={"sql-trace": {"enabled": False}})
    assert f"{PANEL_OFF} Retained SQL and connection evidence is still counted; missing work is not assessed." in str(
        _check(report, "route-time-breakdown")["reason"]
    )


# ported: RuntimeInsightsServiceTests.checksThatReadSqlAreUnavailableWhereThisApplicationsSqlIsNotRecorded
# (report.observations[].limitations contain the reason, RuntimeInsightsServiceTests.java:1030-1037)
def test_an_observation_row_carries_the_capture_caveat_in_its_limitations() -> None:
    run = Run(sql_trace_enabled=False)
    try:
        for _ in range(6):
            run.request("GET /api/orders", 30)
        rows = [o for o in insights_service(run.ctx).report()["observations"] if o["kind"] == "route-time-breakdown"]
    finally:
        run.close()
    assert rows
    assert all(CAVEAT in row["limitations"] for row in rows)


def test_no_caveat_when_the_journal_does_not_record_sql_at_all() -> None:
    run = Run(sources=("http",), sql_trace_enabled=False)  # BootUI gates the caveat on snapshot.records(SQL)
    try:
        check = next(c for c in insights_service(run.ctx).report()["checks"] if c["kind"] == "route-time-breakdown")
    finally:
        run.close()
    assert "SQL capture" not in str(check["reason"])


def test_a_supplier_that_returns_nothing_is_capturing(handles: list[Any]) -> None:
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    handles.append(handle)
    assert handle.context.capture.journal.offer(_SQL)
    service = InsightsService(handle.context.capture.journal, None, 5, None, cast(Any, lambda: None))
    check = next(c for c in service.report()["checks"] if c["kind"] == "safe-method-dml")
    assert check["status"] != "UNAVAILABLE"
    assert check["reason"] is None or "SQL" not in str(check["reason"])


def test_a_check_that_reads_only_connection_evidence_is_unavailable_with_sql_capture_off(
    handles: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        snapshot_module, "PRODUCED_SOURCES", frozenset(snapshot_module.PRODUCED_SOURCES | {"connection"})
    )
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, sql_trace_enabled=False)
    handles.append(handle)
    kind = SimpleNamespace(
        kind="conn-only", title="t", minimum_tier="TIME_WINDOW", reads=frozenset({"connection"}),
        optional_reads=frozenset(), uses_requests=False, evaluate=lambda _snapshot: Evaluation(0),
    )  # fmt: skip
    report = InsightsService(
        handle.context.capture.journal, [kind], 5, None, lambda: SqlCapture.not_recorded(SQL_OFF)
    ).report()
    assert report["checks"][0]["status"] == "UNAVAILABLE"


def test_an_optional_connection_read_with_sql_capture_off_names_the_capture_not_an_unarmed_listener(
    handles: list[Any],
) -> None:
    check = _check(_report(handles, [_HTTP, _SQL], sql_trace_enabled=False), "route-time-breakdown")
    assert CAVEAT in str(check["reason"])  # the listener is off because capture is, which is the reason to give
    assert "not armed" not in str(check["reason"])


def _repeated_sql_and_connections(request_id: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {
            "source": "sql",
            "sql": "select * from orders" if i == 0 else "select * from lines where order_id = ?",
            "requestId": request_id,
            "provenance": "EXECUTION",
            "completedNanos": 100 + i,
            "durationNanos": 0,
            "batchSize": 1,
            "failed": False,
        }
        for i in range(7)
    ]
    events.extend(
        [
            {
                "source": "connection",
                "requestId": request_id,
                "dataSource": "db",
                "checkoutNanos": 0,
                "durationNanos": 30_000_000,
                "statements": 7,
            },
            {
                "source": "connection",
                "requestId": request_id,
                "dataSource": "db",
                "checkoutNanos": 1_000,
                "durationNanos": 5_000_000,
                "statements": 1,
            },
        ]
    )
    return events


# ported: RuntimeInsightsCaptureCounterTests.aCurrentSqlSupplierFailureDoesNotEraseKnownRetainedFindings
@pytest.mark.parametrize("kind", ["repeated-selects", "connections-per-request"])
def test_a_current_sql_supplier_failure_does_not_erase_known_retained_findings(handles: list[Any], kind: str) -> None:
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    handles.append(handle)
    journal = handle.context.capture.journal
    for index in range(3):
        request_id = f"r{index + 1}"
        for event in _repeated_sql_and_connections(request_id):
            assert journal.offer(event)
        assert journal.offer({**_HTTP, "requestId": request_id, "route": "GET /orders", "routeTemplate": "/orders"})

    unavailable = False

    def supplier() -> SqlCapture:
        if unavailable:
            raise RuntimeError("controlled current capture-status failure")
        return SqlCapture.capturing()

    service = InsightsService(journal, sql_capture=supplier)
    retained = [row["id"] for row in service.report()["observations"] if row["kind"] == kind]
    assert len(retained) == 1

    unavailable = True
    after = service.report()

    after_rows = [row for row in after["observations"] if row["kind"] == kind]
    assert [row["id"] for row in after_rows] == retained
    assert service.insight(str(retained[0]))["available"] is True
    check = _check(after, kind)
    assert "Retained SQL and connection evidence is still counted; missing work is not assessed." in str(
        check["reason"]
    )
    assert any(
        "Retained SQL and connection evidence is still counted; missing work is not assessed." in limitation
        for limitation in after_rows[0]["limitations"]
    )


# ported: EventLoopBlockingTests.r2SqlOnlyCaptureGapsDoNotEraseRetainedJdbcExecutions
def test_sql_capture_gaps_do_not_erase_retained_sql_executions(handles: list[Any]) -> None:
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, sql_trace_enabled=False)
    handles.append(handle)
    journal = handle.context.capture.journal
    assert journal.offer(
        {
            "source": "sql",
            "sql": "update orders set status = ?",
            "requestId": "r1",
            "provenance": "EXECUTION",
            "failed": False,
        }
    )
    assert journal.offer({**_HTTP, "method": "GET"})
    report = insights_service(handle.context).report()
    check = _check(report, "safe-method-dml")
    assert check["status"] == "EVALUATED"
    assert check["eligibleRequests"] == 1
    assert CAVEAT in str(check["reason"])


@pytest.mark.parametrize("capture", [SqlCapture.not_recorded(SQL_OFF), SqlCapture.recorded_except("partial capture")])
def test_zero_statement_connection_needs_complete_recorded_sql_capture(handles: list[Any], capture: SqlCapture) -> None:
    events = [
        {
            "source": "sql",
            "sql": "select ?",
            "requestId": "r1",
            "provenance": "EXECUTION",
            "completedNanos": index,
            "failed": False,
        }
        for index in range(3)
    ]
    events.extend(
        [
            {**_HTTP, "requestId": "r1"},
            {**_HTTP, "requestId": "r2", "route": "GET /x", "routeTemplate": "/x"},
            {"source": "connection", "requestId": "r2", "dataSource": "db", "statements": 0},
        ]
    )
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    handles.append(handle)
    for event in events:
        assert handle.context.capture.journal.offer(event)
    report = InsightsService(handle.context.capture.journal, sql_capture=lambda: capture).report()
    check = _check(report, "repeated-selects")
    assert check["eligibleRequests"] == 1
    assert "1 requests or executions had no observed SQL execution or zero-statement connection" in str(check["reason"])


def test_zero_statement_connection_is_not_eligible_when_connection_source_is_unrecorded(
    handles: list[Any],
) -> None:
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    handles.append(handle)
    assert handle.context.capture.journal.offer({**_HTTP, "requestId": "r1"})
    assert handle.context.capture.journal.offer(
        {"source": "connection", "requestId": "r1", "dataSource": "db", "statements": 0}
    )
    snapshot = snapshot_module.project(handle.context.capture.journal)

    class ConnectionUnavailableSnapshot(snapshot_module.Snapshot):
        def available(self, source: str) -> bool:
            return False if source == "connection" else super().available(source)

    unavailable = ConnectionUnavailableSnapshot(**vars(snapshot))
    request = project_requests(unavailable, "sql", "connection")[0]
    assert not repeated_selects._sql_execution_eligible(request, unavailable)


def test_partial_check_keeps_all_unseen_caveats_after_the_dropped_reason(handles: list[Any]) -> None:
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        sql_trace_enabled=False,
        runtime_journal_sources=("http", "sql"),
    )
    handles.append(handle)
    journal = handle.context.capture.journal
    assert journal.offer(
        {
            "source": "sql",
            "sql": "select * from orders",
            "requestId": "r1",
            "provenance": "EXECUTION",
            "failed": False,
        }
    )
    assert journal.offer(_HTTP)
    journal.count_dropped("sql")
    check = _check(insights_service(handle.context).report(), "repeated-selects")
    reason = str(check["reason"])
    assert check["status"] == "PARTIAL"
    assert reason.startswith("The journal dropped 1 events this observation reads")
    assert CAVEAT in reason
    assert (
        "Without the transaction source, which the runtime journal does not record, its evidence is not counted."
        in reason
    )
