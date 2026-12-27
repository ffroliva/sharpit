"""FastAPI integration and journal tests for the ``work-after-response`` Runtime Insights check."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import BackgroundTasks, FastAPI
from sharpit import install
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights import snapshot as snapshot_module
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.masking import Exposure, Masker

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy

MS = 1_000_000
KIND = "work-after-response"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Any]:
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'work_after.db'}")
    with eng.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        conn.exec_driver_sql("INSERT INTO items VALUES (1, 'seed')")
    try:
        yield eng
    finally:
        eng.dispose()


def _observations(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in report["observations"] if row["kind"] == KIND]


def _check(report: dict[str, Any]) -> dict[str, Any]:
    return next(check for check in report["checks"] if check["kind"] == KIND)


def _offer_http(
    journal: RuntimeJournal,
    request_id: str,
    route: str,
    *,
    start_ns: int = 1_000 * MS,
    response_ended_ns: int | None = 1_020 * MS,
    call_ended_ns: int | None = 1_100 * MS,
    status: int = 200,
    method: str = "GET",
) -> None:
    finished = response_ended_ns if response_ended_ns is not None else (call_ended_ns or start_ns)
    info = RequestInfo(
        request_id,
        "ctx",
        method,
        route,
        None,
        start_ns,
        finished,
        response_ended_ns=response_ended_ns,
        call_ended_ns=call_ended_ns,
    )
    journal.offer(http_event(info, [], 1_700_000_000_000_000_000, status, route))


def _offer_sql(
    journal: RuntimeJournal,
    request_id: str,
    sql: str,
    *,
    completed_ns: int,
    duration_ns: int = 2 * MS,
    failed: bool = False,
    call_site: str = "app.jobs:run:10",
) -> None:
    journal.offer(
        {
            "source": "sql",
            "sql": sql,
            "traceId": None,
            "requestId": request_id,
            "thread": "worker-1",
            "durationNanos": duration_ns,
            "startedAt": 1_700_000_000_000,
            "dataSource": "db",
            "failed": failed,
            "phase": None,
            "completedNanos": completed_ns,
            "codePathStamp": 0,
            "provenance": "EXECUTION",
            "batchSize": 1,
            "callSite": call_site,
            "rowCount": None,
        }
    )


# ported: WorkAfterResponseTests.workStillRunningAfterTheResponseThatRanSqlIsReportedFromOneRequest
def test_background_tasks_sql_is_reported_with_route_statement_count_and_time(engine: Any) -> None:
    app = FastAPI()

    def run_audit_queries() -> None:
        with engine.connect() as conn:
            for item_id in (1, 1, 1):
                conn.execute(sa.text("SELECT id FROM items WHERE id = :id"), {"id": item_id}).fetchall()

    @app.get("/orders")
    def orders(tasks: BackgroundTasks) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(run_audit_queries)
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        assert TestClient(app).get("/orders").status_code == 200
        service = insights_service(handle.context)
        report = service.report()
        found = _observations(report)
        assert len(found) == 1
        row = found[0]
        assert row["subject"] == "GET /orders"
        assert row["status"] == "OBSERVED"
        assert row["affected"] == 1
        assert row["eligible"] == 1
        assert row["listed"] is True
        sentence = str(row["sentence"])
        assert "`GET /orders`" in sentence
        assert "BackgroundTasks" in sentence
        assert "3 SQL statements" in sentence
        assert "ms" in sentence
        detail = service.insight(str(row["id"]))
        assert detail["available"] is True
        assert detail["rows"][0]["cells"][1] == "BackgroundTasks"
        assert "3 SQL statements" in detail["rows"][0]["cells"][2]
        assert detail["rows"][0]["cells"][3] == "completed"
        assert detail["rows"][0]["cells"][4].endswith(" ms")
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.fastReadOnlyFireAndForgetTaskIsUnlistedWhileSignificantOrFailedStaysListed
def test_fast_read_only_background_task_is_unlisted_while_three_statements_or_50ms_or_write_is_listed() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))

    # 1 fast SELECT (2 ms) -> OBSERVED, unlisted
    _offer_http(
        journal, "r-fast", "/fast-read", start_ns=1_000 * MS, response_ended_ns=1_010 * MS, call_ended_ns=1_020 * MS
    )
    _offer_sql(journal, "r-fast", "SELECT id FROM items WHERE id = ?", completed_ns=1_015 * MS, duration_ns=2 * MS)

    # 3 fast SELECTs (2 ms each) -> prominent (3 statements)
    _offer_http(
        journal, "r-three", "/three-reads", start_ns=2_000 * MS, response_ended_ns=2_010 * MS, call_ended_ns=2_030 * MS
    )
    for offset in (13, 17, 21):
        _offer_sql(
            journal,
            "r-three",
            "SELECT id FROM items WHERE id = ?",
            completed_ns=(2_000 + offset) * MS,
            duration_ns=2 * MS,
        )

    # 1 slow SELECT (55 ms after response) -> prominent (>= 50 ms)
    _offer_http(
        journal, "r-slow", "/slow-read", start_ns=3_000 * MS, response_ended_ns=3_010 * MS, call_ended_ns=3_070 * MS
    )
    _offer_sql(journal, "r-slow", "SELECT id FROM items WHERE id = ?", completed_ns=3_067 * MS, duration_ns=55 * MS)

    # 1 fast INSERT (2 ms) -> prominent (write)
    _offer_http(
        journal, "r-write", "/fast-write", start_ns=4_000 * MS, response_ended_ns=4_010 * MS, call_ended_ns=4_020 * MS
    )
    _offer_sql(journal, "r-write", "INSERT INTO items (name) VALUES (?)", completed_ns=4_015 * MS, duration_ns=2 * MS)

    by_subject = {row["subject"]: row for row in _observations(InsightsService(journal).report())}
    assert set(by_subject) == {"GET /fast-read", "GET /three-reads", "GET /slow-read", "GET /fast-write"}
    assert by_subject["GET /fast-read"]["status"] == "OBSERVED"
    assert by_subject["GET /fast-read"]["listed"] is False
    assert by_subject["GET /fast-read"]["unlistedReason"] == listing.ON_REQUEST
    assert by_subject["GET /three-reads"]["listed"] is True
    assert by_subject["GET /slow-read"]["listed"] is True
    assert by_subject["GET /fast-write"]["listed"] is True


# ported: WorkAfterResponseTests.aFailureAfterTheResponseIsNamed
def test_background_task_sql_failure_after_response_is_reported_and_listed(engine: Any) -> None:
    app = FastAPI()

    def failing_bg() -> None:
        with contextlib.suppress(sa.exc.OperationalError), engine.connect() as conn:
            conn.exec_driver_sql("SELECT * FROM missing_table")

    @app.get("/bg-fail")
    def bg_fail(tasks: BackgroundTasks) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(failing_bg)
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        assert TestClient(app).get("/bg-fail").status_code == 200
        service = insights_service(handle.context)
        found = _observations(service.report())
        assert len(found) == 1
        row = found[0]
        assert row["listed"] is True
        assert "failed" in str(row["sentence"])
        detail = service.insight(str(row["id"]))
        assert "failed" in detail["rows"][0]["cells"][3]
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.theCounterexampleThatWaitsForItsWorkIsNotReported
def test_waited_for_sql_before_response_is_not_reported(engine: Any) -> None:
    app = FastAPI()

    @app.get("/waits")
    def waits() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT id FROM items")).fetchall()
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        assert TestClient(app).get("/waits").status_code == 200
        report = insights_service(handle.context).report()
        assert _observations(report) == []
        assert _check(report)["status"] == "EVALUATED"
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.aLibraryHandoffThatRecordedNothingIsNeverCounted
def test_background_task_without_recorded_io_is_not_counted(engine: Any) -> None:
    app = FastAPI()
    ran: list[bool] = []

    def pure_python() -> None:
        ran.append(True)

    @app.get("/noop-bg")
    def noop_bg(tasks: BackgroundTasks) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(pure_python)
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        assert TestClient(app).get("/noop-bg").status_code == 200
        assert ran == [True]
        report = insights_service(handle.context).report()
        assert _observations(report) == []
        assert _check(report)["status"] == "EVALUATED"
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.itReadsRestCallsAsWork
def test_rest_mail_and_ai_calls_after_response_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        snapshot_module, "PRODUCED_SOURCES", snapshot_module.PRODUCED_SOURCES | frozenset({"rest-client"})
    )
    journal = RuntimeJournal(sources=("http", "rest-client", "mail", "ai"))

    _offer_http(journal, "r-rest", "/rest", start_ns=1_000 * MS, response_ended_ns=1_010 * MS, call_ended_ns=1_030 * MS)
    journal.offer(
        {
            "source": "rest-client",
            "requestId": "r-rest",
            "method": "POST",
            "authority": "audit:8080",
            "path": "/events",
            "status": 202,
            "completedNanos": 1_025 * MS,
            "durationNanos": 5 * MS,
            "failed": False,
        }
    )

    _offer_http(journal, "r-mail", "/mail", start_ns=2_000 * MS, response_ended_ns=2_010 * MS, call_ended_ns=2_030 * MS)
    journal.offer(
        {
            "source": "mail",
            "requestId": "r-mail",
            "recipients": 1,
            "attachments": 0,
            "sent": True,
            "failed": False,
            "completedNanos": 2_020 * MS,
            "durationNanos": -1,
        }
    )

    _offer_http(journal, "r-ai", "/ai", start_ns=3_000 * MS, response_ended_ns=3_010 * MS, call_ended_ns=3_050 * MS)
    journal.offer(
        {
            "source": "ai",
            "requestId": "r-ai",
            "operation": "chat",
            "completedNanos": 3_040 * MS,
            "durationNanos": 20 * MS,
            "failed": False,
        }
    )

    by_subject = {row["subject"]: row for row in _observations(InsightsService(journal).report())}
    assert set(by_subject) == {"GET /rest", "GET /mail", "GET /ai"}
    assert by_subject["GET /rest"]["listed"] is True
    assert by_subject["GET /mail"]["listed"] is True
    assert by_subject["GET /ai"]["listed"] is True


# ported: WorkAfterResponseTests.withoutTheAgentItDoesNotApply
def test_work_after_response_not_applicable_when_ids_withheld_or_no_evidence_sources() -> None:
    only_http = RuntimeJournal(sources=("http",))
    _offer_http(only_http, "r1", "/orders")
    no_evidence = _check(InsightsService(only_http).report())
    assert no_evidence["status"] == "NOT_APPLICABLE"
    assert "agent.executors" not in str(no_evidence["reason"])

    withheld = RuntimeJournal(sources=("http", "sql"), masker=Masker(Exposure.METADATA_ONLY, True))
    _offer_http(withheld, "r1", "/orders")
    meta_check = _check(InsightsService(withheld).report())
    assert meta_check["status"] == "NOT_APPLICABLE"
    assert "METADATA_ONLY" in str(meta_check["reason"])
