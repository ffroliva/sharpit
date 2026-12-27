"""FastAPI integration and journal tests for the ``work-after-response`` Runtime Insights check."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask

from fastapi import BackgroundTasks, Depends, FastAPI, Response
from sharpit import install
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.transaction_journal import event_packet as tx_packet
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights import snapshot as snapshot_module
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.masking import Exposure, Masker

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")

pytestmark = pytest.mark.needs_sqlalchemy

MS = 1_000_000
KIND = "work-after-response"


class _Base(orm.DeclarativeBase):
    pass


class _Item(_Base):
    __tablename__ = "items"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String, unique=True)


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


def _offer_tx(
    journal: RuntimeJournal,
    request_id: str,
    *,
    start_ns: int,
    duration_ns: int,
    rolled_back: bool = False,
    failure_class: str | None = None,
    method: str = "app.db:get_db:10",
) -> None:
    event, _, _ = tx_packet(
        epoch_millis=1_700_000_000_000,
        duration_nanos=duration_ns,
        trace_id=None,
        request_id=request_id,
        thread="worker-1",
        end_thread="worker-1",
        failed_or_slow=failure_class is not None,
        method=method,
        rolled_back=rolled_back,
        nested=False,
        savepoint=False,
        start_nanos=start_ns,
        fail_cls=failure_class,
        begun=True,
        boundary_known=True,
    )
    journal.offer(dict(event))


def test_yield_dependency_exit_is_named_separately_from_background_tasks(engine: Any) -> None:
    app = FastAPI()
    dep_exit_ns: list[int] = []

    def get_db() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
            dep_exit_ns.append(time.perf_counter_ns())
            session.commit()
        finally:
            session.close()

    def bg_query() -> None:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT id FROM items")).fetchall()

    dep = Depends(get_db)

    @app.post("/both")
    def both(tasks: BackgroundTasks, db: Any = dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="written-in-yield"))
        tasks.add_task(bg_query)
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        response = TestClient(app).post("/both")
        assert response.status_code == 200
        journal = handle.context.capture.journal
        assert journal is not None
        http_rec = journal.records("http")[0]
        response_ended = http_rec["responseEndedAt"]
        assert isinstance(response_ended, int)
        assert len(dep_exit_ns) == 1
        service = insights_service(handle.context)
        found = _observations(service.report())
        assert len(found) == 1
        row = found[0]
        detail = service.insight(str(row["id"]))
        tasks_seen = [r["cells"][1] for r in detail["rows"]]
        assert "BackgroundTasks" in tasks_seen
        if dep_exit_ns[0] > response_ended:
            assert "yield dependency exit" in tasks_seen
            assert "yield" in str(row["sentence"])
            assert "BackgroundTasks" in str(row["sentence"])
            assert row["listed"] is True
        else:
            assert "yield dependency exit" not in tasks_seen
    finally:
        handle.uninstall_capture()


def test_yield_dependency_failed_commit_after_200_is_reported_from_one_request(tmp_path: Path) -> None:
    fk_engine = sa.create_engine(f"sqlite:///{tmp_path / 'fk.db'}")

    @sa.event.listens_for(fk_engine, "connect")
    def enable_fk(dbapi_conn: Any, _record: object) -> None:
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    with fk_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE child ("
            "id INTEGER PRIMARY KEY, pid INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
        )

    app = FastAPI()
    dep_exit_ns: list[int] = []

    def get_db() -> Iterator[Any]:
        session = orm.Session(fk_engine)
        try:
            yield session
            dep_exit_ns.append(time.perf_counter_ns())
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    dep = Depends(get_db)

    @app.post("/deferred-commit")
    def deferred_commit(db: Any = dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("INSERT INTO child VALUES (1, 999)"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[fk_engine])
    try:
        response = TestClient(app, raise_server_exceptions=False).post("/deferred-commit")
        with fk_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM child").scalar() == 0
        service = insights_service(handle.context)
        report = service.report()
        found = _observations(report)
        if response.status_code == 200:
            assert len(found) == 1
            row = found[0]
            assert row["status"] == "OBSERVED"
            assert row["listed"] is True
            assert row["affected"] == 1
            sentence = str(row["sentence"])
            assert "yield" in sentence
            assert "200" in sentence
            assert "failed" in sentence
            assert "IntegrityError" in sentence
            detail = service.insight(str(row["id"]))
            assert detail["rows"][0]["cells"][1] == "yield dependency exit"
            assert "IntegrityError" in detail["rows"][0]["cells"][3]
            assert any("commit()" in tip for tip in row["whatToCheck"])
        else:
            assert response.status_code == 500
            assert found == []
    finally:
        handle.uninstall_capture()
        fk_engine.dispose()


def test_yield_dependency_failed_orm_flush_in_commit_after_200_is_reported(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
            session.commit()
        finally:
            session.close()

    dep = Depends(get_db)

    @app.post("/dup-commit")
    def dup_commit(db: Any = dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=1, name="duplicate-pk"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        response = TestClient(app, raise_server_exceptions=False).post("/dup-commit")
        service = insights_service(handle.context)
        found = _observations(service.report())
        if response.status_code == 200:
            assert len(found) == 1
            row = found[0]
            assert row["listed"] is True
            assert "yield" in str(row["sentence"])
            assert "200" in str(row["sentence"])
            assert "IntegrityError" in str(row["sentence"])
            detail = service.insight(str(row["id"]))
            assert detail["rows"][0]["cells"][1] == "yield dependency exit"
            assert "IntegrityError" in detail["rows"][0]["cells"][3]
        else:
            assert response.status_code == 500
            assert found == []
    finally:
        handle.uninstall_capture()


def test_yield_dependency_exit_cases_in_journal_are_distinguished_and_prominent() -> None:
    journal = RuntimeJournal(sources=("http", "sql", "transaction"))

    # Case A: write before response, deferred commit failed in yield exit after 200
    journal.offer(
        {
            "source": "http",
            "requestId": "r-fail",
            "method": "POST",
            "path": "/commit-fail",
            "routeTemplate": "/commit-fail",
            "route": "POST /commit-fail",
            "status": 200,
            "epochMillis": 1_700_000_000_000,
            "startNanos": 1_000 * MS,
            "durationNanos": 10 * MS,
            "responseEndedAt": 1_010 * MS,
            "dependencyExitAt": 1_012 * MS,
            "callEndedAt": 1_025 * MS,
            "afterResponseError": "sqlalchemy.exc.IntegrityError",
            "afterResponseErrorOrigin": "yield-dependency",
            "traceId": None,
            "thread": "t",
            "operation": None,
        }
    )
    _offer_sql(journal, "r-fail", "INSERT INTO items (name) VALUES (?)", completed_ns=1_005 * MS, duration_ns=2 * MS)
    _offer_tx(journal, "r-fail", start_ns=1_002 * MS, duration_ns=18 * MS, rolled_back=False)

    # Case B: write before response, commit succeeded in yield exit after 200
    journal.offer(
        {
            "source": "http",
            "requestId": "r-commit",
            "method": "POST",
            "path": "/commit-ok",
            "routeTemplate": "/commit-ok",
            "route": "POST /commit-ok",
            "status": 200,
            "epochMillis": 1_700_000_000_000,
            "startNanos": 2_000 * MS,
            "durationNanos": 10 * MS,
            "responseEndedAt": 2_010 * MS,
            "dependencyExitAt": 2_012 * MS,
            "callEndedAt": 2_025 * MS,
            "traceId": None,
            "thread": "t",
            "operation": None,
        }
    )
    _offer_sql(journal, "r-commit", "INSERT INTO items (name) VALUES (?)", completed_ns=2_005 * MS, duration_ns=2 * MS)
    _offer_tx(journal, "r-commit", start_ns=2_002 * MS, duration_ns=18 * MS, rolled_back=False)

    service = InsightsService(journal)
    by_subject = {row["subject"]: row for row in _observations(service.report())}
    assert set(by_subject) == {"POST /commit-fail", "POST /commit-ok"}

    fail_row = by_subject["POST /commit-fail"]
    assert fail_row["listed"] is True
    assert "yield" in str(fail_row["sentence"])
    assert "200" in str(fail_row["sentence"])
    assert "IntegrityError" in str(fail_row["sentence"])
    fail_detail = service.insight(str(fail_row["id"]))
    assert fail_detail["rows"][0]["cells"][1] == "yield dependency exit"
    assert fail_detail["rows"][0]["cells"][3] == "failed: IntegrityError"

    commit_row = by_subject["POST /commit-ok"]
    assert commit_row["listed"] is True
    assert "yield" in str(commit_row["sentence"])
    commit_detail = service.insight(str(commit_row["id"]))
    assert commit_detail["rows"][0]["cells"][1] == "yield dependency exit"
    assert "commit after response" in commit_detail["rows"][0]["cells"][2]
    assert commit_detail["rows"][0]["cells"][3] == "completed"


def test_closing_session_and_returning_connection_after_response_is_not_work(engine: Any) -> None:
    app = FastAPI()
    dep_exit_ns: list[int] = []

    def get_db_close_only() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
            dep_exit_ns.append(time.perf_counter_ns())
        finally:
            session.close()

    def get_db_commit_only() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
            session.commit()
        finally:
            session.close()

    def get_conn_close_only() -> Iterator[Any]:
        conn = engine.connect()
        try:
            yield conn
        finally:
            conn.close()

    close_dep = Depends(get_db_close_only)
    commit_dep = Depends(get_db_commit_only)
    conn_dep = Depends(get_conn_close_only)

    @app.get("/read-close")
    def read_close(db: Any = close_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("SELECT id FROM items")).fetchall()
        return {"ok": True}

    @app.get("/conn-close")
    def conn_close(conn: Any = conn_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        conn.execute(sa.text("SELECT id FROM items")).fetchall()
        return {"ok": True}

    @app.post("/commit-in-handler")
    def commit_in_handler(db: Any = close_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("INSERT INTO items (id, name) VALUES (10, 'in-handler')"))
        db.commit()
        return {"ok": True}

    @app.get("/read-commit-close")
    def read_commit_close(db: Any = commit_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("SELECT id FROM items")).fetchall()
        return {"ok": True}

    @app.post("/yield-write-control")
    def yield_write_control(db: Any = commit_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=11, name="in-yield-control"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        client = TestClient(app)
        assert client.get("/read-close").status_code == 200
        assert client.get("/conn-close").status_code == 200
        assert client.post("/commit-in-handler").status_code == 200
        assert client.get("/read-commit-close").status_code == 200
        report = insights_service(handle.context).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []

        journal = handle.context.capture.journal
        assert journal is not None
        first_http = journal.records("http")[0]
        response_ended = first_http["responseEndedAt"]
        assert isinstance(response_ended, int)
        # Positive control: genuine write committed in yield exit is still reported when exit runs after response
        assert client.post("/yield-write-control").status_code == 200
        after_control = _observations(insights_service(handle.context).report())
        if dep_exit_ns[0] > response_ended:
            assert [row["subject"] for row in after_control] == ["POST /yield-write-control"]
        else:
            assert after_control == []
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.aBodyThatFailedBeforeTheResponseIsNotALateFailure
def test_closing_session_after_handled_pre_response_sql_error_is_not_after_response_failure(engine: Any) -> None:
    app = FastAPI()

    def get_db_close_only() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
        finally:
            session.close()

    close_dep = Depends(get_db_close_only)

    @app.post("/handled-error")
    def handled_error(db: Any = close_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(sa.exc.IntegrityError):
            db.execute(sa.text("INSERT INTO items (id, name) VALUES (1, 'dup-before-response')"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        assert TestClient(app).post("/handled-error").status_code == 200
        report = insights_service(handle.context).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []
    finally:
        handle.uninstall_capture()


class _RawAsgi:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._handler(scope, receive, send)


def _http_scope(method: str, path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def test_streaming_response_sql_between_chunks_is_not_after_response_while_background_task_is(engine: Any) -> None:
    app = FastAPI()

    @app.get("/stream")
    def stream_chunks() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def generate() -> Iterator[bytes]:
            try:
                yield b"chunk-1\n"
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT id FROM items").fetchall()
                yield b"chunk-2\n"
                with engine.begin() as conn:
                    conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (20, 'during-stream')")
                yield b"chunk-3\n"
            finally:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT COUNT(*) FROM items").scalar()

        return StreamingResponse(generate())

    @app.get("/stream-bg")
    def stream_with_bg() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def after_stream() -> None:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (21, 'after-stream')")

        def generate() -> Iterator[bytes]:
            yield b"a"
            yield b"b"

        return StreamingResponse(generate(), background=BackgroundTask(after_stream))

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        client = TestClient(app)
        resp = client.get("/stream")
        assert resp.status_code == 200
        assert resp.content == b"chunk-1\nchunk-2\nchunk-3\n"
        report = insights_service(handle.context).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []

        # Positive control: a BackgroundTask attached to a StreamingResponse still runs after the final chunk
        bg_resp = client.get("/stream-bg")
        assert bg_resp.status_code == 200
        found = _observations(insights_service(handle.context).report())
        assert [row["subject"] for row in found] == ["GET /stream-bg"]
        assert found[0]["listed"] is True
    finally:
        handle.uninstall_capture()


async def _recv_empty() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _recv_disconnect() -> dict[str, Any]:
    return {"type": "http.disconnect"}


async def _send_noop(_message: dict[str, Any]) -> None:
    return None


async def _run_mid_stream_disconnect(app: FastAPI, path: str) -> None:
    chunk_sent = asyncio.Event()

    async def recv_mid() -> dict[str, Any]:
        await chunk_sent.wait()
        return {"type": "http.disconnect"}

    async def send_mid(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body") == b"first":
            chunk_sent.set()

    await app(_http_scope("GET", path), recv_mid, send_mid)


async def _run_broken_final_send(app: FastAPI, path: str) -> None:
    async def send_broken(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise ConnectionResetError("client closed socket")

    with pytest.raises(ConnectionResetError):
        await app(_http_scope("GET", path), _recv_empty, send_broken)


def _disconnect_app(engine: Any) -> FastAPI:
    app = FastAPI()

    def cleanup_sql() -> Iterator[Any]:
        try:
            yield None
        finally:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (30, 'disconnect-cleanup')")

    cleanup_dep = Depends(cleanup_sql)

    @app.get("/stream-disconnect")
    async def stream_disconnect(background_tasks: BackgroundTasks) -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def after_disconnect() -> None:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (31, 'bg-after-disconnect')")

        background_tasks.add_task(after_disconnect)

        async def generate() -> AsyncIterator[bytes]:
            try:
                yield b"first"
                await asyncio.sleep(0.05)
                yield b"second"
            finally:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT id FROM items").fetchall()

        return StreamingResponse(generate())

    @app.get("/send-fails")
    def send_fails(_: Any = cleanup_dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        return {"ok": True}

    @app.get("/normal-bg-control")
    def normal_bg_control(background_tasks: BackgroundTasks) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        def post_work() -> None:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (33, 'normal-control')")

        background_tasks.add_task(post_work)
        return {"ok": True}

    async def raw_after_disconnect(_scope: Any, receive: Any, send: Any) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (34, 'late-after-disconnect')")

    app.add_route("/raw-disconnect", _RawAsgi(raw_after_disconnect), methods=["GET"])
    return app


def test_client_disconnect_during_stream_or_final_send_is_not_after_response(engine: Any) -> None:
    app = _disconnect_app(engine)
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:

        async def _run_disconnects() -> None:
            await _run_mid_stream_disconnect(app, "/stream-disconnect")
            await _run_broken_final_send(app, "/send-fails")
            await app(_http_scope("GET", "/raw-disconnect"), _recv_disconnect, _send_noop)

        asyncio.run(_run_disconnects())
        journal = handle.context.capture.journal
        assert journal is not None
        http_events = journal.records("http")
        assert len(http_events) == 3
        for event in http_events:
            assert event["responseEndedAt"] is None
        assert _observations(insights_service(handle.context).report()) == []

        # Positive control: a completed request with BackgroundTasks SQL is still reported
        assert TestClient(app).get("/normal-bg-control").status_code == 200
        found = _observations(insights_service(handle.context).report())
        assert [row["subject"] for row in found] == ["GET /normal-bg-control"]
    finally:
        handle.uninstall_capture()


def _head_and_304_app(engine: Any) -> FastAPI:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
        finally:
            session.close()

    dep = Depends(get_db)

    @app.head("/head-sql")
    def head_sql(db: Any = dep) -> Response:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("SELECT id FROM items")).fetchall()
        return Response(status_code=200)

    @app.head("/head-stream")
    def head_stream() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def generate() -> Iterator[bytes]:
            yield b"a"
            with engine.connect() as conn:
                conn.exec_driver_sql("SELECT id FROM items").fetchall()
            yield b"b"

        return StreamingResponse(generate())

    @app.get("/not-modified")
    def not_modified(db: Any = dep) -> Response:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("SELECT id FROM items")).fetchall()
        return Response(status_code=304)

    @app.get("/not-modified-bg")
    def not_modified_bg(background_tasks: BackgroundTasks) -> Response:  # pyright: ignore[reportUnusedFunction]
        def audit() -> None:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (40, 'audit-304')")

        background_tasks.add_task(audit)
        return Response(status_code=304)

    async def raw_headers_only(scope: Any, _receive: Any, send: Any) -> None:
        status = 304 if scope["path"] == "/raw-304" else 200
        await send({"type": "http.response.start", "status": status, "headers": []})
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT id FROM items").fetchall()

    app.add_route("/raw-304", _RawAsgi(raw_headers_only), methods=["GET"])
    app.add_route("/raw-head", _RawAsgi(raw_headers_only), methods=["HEAD"])
    return app


def test_head_request_and_304_without_body_produce_no_false_after_response(engine: Any) -> None:
    app = _head_and_304_app(engine)
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        client = TestClient(app)
        assert client.head("/head-sql").status_code == 200
        assert client.head("/head-stream").status_code == 200
        assert client.get("/not-modified").status_code == 304

        async def _run_raw() -> None:
            await app(_http_scope("GET", "/raw-304"), _recv_empty, _send_noop)
            await app(_http_scope("HEAD", "/raw-head"), _recv_empty, _send_noop)

        asyncio.run(_run_raw())
        journal = handle.context.capture.journal
        assert journal is not None
        by_path = {event["path"]: event for event in journal.records("http")}
        assert by_path["/raw-304"]["responseEndedAt"] is None
        assert by_path["/raw-head"]["responseEndedAt"] is None
        report = insights_service(handle.context).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []

        # Positive control: genuine BackgroundTasks write after a 304 response is still reported
        assert client.get("/not-modified-bg").status_code == 304
        found = _observations(insights_service(handle.context).report())
        assert [row["subject"] for row in found] == ["GET /not-modified-bg"]
    finally:
        handle.uninstall_capture()


def _offer_http_with_bounds(
    journal: RuntimeJournal,
    request_id: str,
    method: str,
    route: str,
    *,
    started_ms: int = 1_700_000_000_000,
    start_ns: int = 1_000 * MS,
    response_ended_ns: int = 1_030 * MS,
    call_ended_ns: int = 1_031 * MS,
    status: int = 200,
    children_sampled: bool = True,
) -> None:
    journal.offer(
        {
            "source": "http",
            "requestId": request_id,
            "method": method,
            "path": route,
            "routeTemplate": route,
            "route": f"{method} {route}",
            "status": status,
            "epochMillis": started_ms,
            "startNanos": start_ns,
            "durationNanos": response_ended_ns - start_ns,
            "responseEndedAt": response_ended_ns,
            "callEndedAt": call_ended_ns,
            "childrenSampled": children_sampled,
            "traceId": None,
            "thread": "t",
            "operation": None,
        }
    )


# ported: WorkAfterResponseTests.workStillRunningAfterTheResponseThatRanSqlIsReportedFromOneRequest
# ported: WorkAfterResponseTests.aWaitedForTaskWhoseHandoffClosedJustAfterTheResponseIsNotReported
def test_create_task_work_ending_after_http_event_is_found_by_request_id(engine: Any) -> None:
    app = FastAPI()
    release = asyncio.Event()
    finished = asyncio.Event()
    tasks: set[asyncio.Task[None]] = set()

    @app.post("/detached-write")
    async def detached_write() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        async def late_work() -> None:
            await release.wait()
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (50, 'from-create-task')")
            finished.set()

        task = asyncio.create_task(late_work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"ok": True}

    @app.post("/awaited-task")
    async def awaited_task() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        async def inline_work() -> None:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO items (id, name) VALUES (51, 'awaited-create-task')")

        await asyncio.create_task(inline_work())
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:

        async def _run() -> None:
            await app(_http_scope("POST", "/detached-write"), _recv_empty, _send_noop)
            await app(_http_scope("POST", "/awaited-task"), _recv_empty, _send_noop)
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=5.0)

        asyncio.run(_run())
        journal = handle.context.capture.journal
        assert journal is not None
        by_path = {event["path"]: event for event in journal.records("http")}
        detached_http = by_path["/detached-write"]
        detached_sql = [s for s in journal.records("sql") if s.get("requestId") == detached_http["requestId"]]
        assert len(detached_sql) == 1
        assert int(str(detached_sql[0]["completedNanos"])) > int(str(detached_http["callEndedAt"]))

        service = insights_service(handle.context)
        found = _observations(service.report())
        assert [row["subject"] for row in found] == ["POST /detached-write"]
        row = found[0]
        assert row["status"] == "OBSERVED"
        assert row["listed"] is True
        assert row["affected"] == 1
        assert "create_task" in str(row["sentence"])
        assert "1 SQL statement" in str(row["sentence"])
        detail = service.insight(str(row["id"]))
        assert detail["rows"][0]["cells"][1] == "detached task"
        assert "1 SQL statement" in detail["rows"][0]["cells"][2]
        assert detail["rows"][0]["cells"][3] == "completed"
        assert any("create_task" in tip for tip in row["whatToCheck"])
    finally:
        handle.uninstall_capture()


# ported: WorkAfterResponseTests.aFastTaskStartingLongAfterTheResponseIsReported
# ported: WorkAfterResponseTests.anUnmarkedLateTaskUsesTheActualResponseBoundaryNotItsStart
def test_fast_detached_task_starting_long_after_response_measures_only_its_work_duration() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_http_with_bounds(
        journal,
        "r-write",
        "GET",
        "/late-write",
        start_ns=1_000 * MS,
        response_ended_ns=1_030 * MS,
        call_ended_ns=1_031 * MS,
    )
    _offer_sql(journal, "r-write", "INSERT INTO items (name) VALUES (?)", completed_ns=1_202 * MS, duration_ns=2 * MS)

    _offer_http_with_bounds(
        journal,
        "r-read",
        "GET",
        "/late-read",
        start_ns=2_000 * MS,
        response_ended_ns=2_030 * MS,
        call_ended_ns=2_031 * MS,
    )
    _offer_sql(journal, "r-read", "SELECT id FROM items", completed_ns=2_202 * MS, duration_ns=2 * MS)

    service = InsightsService(journal)
    by_subject = {row["subject"]: row for row in _observations(service.report())}
    assert set(by_subject) == {"GET /late-write", "GET /late-read"}

    write_row = by_subject["GET /late-write"]
    assert write_row["listed"] is True
    write_detail = service.insight(str(write_row["id"]))
    assert write_detail["rows"][0]["cells"][1] == "detached task"
    assert write_detail["rows"][0]["cells"][4] == "2.0 ms"

    read_row = by_subject["GET /late-read"]
    assert read_row["status"] == "OBSERVED"
    assert read_row["listed"] is False
    read_detail = service.insight(str(read_row["id"]))
    assert read_detail["rows"][0]["cells"][1] == "detached task"
    assert read_detail["rows"][0]["cells"][4] == "2.0 ms"


# ported: WorkAfterResponseTests.aFailureAfterTheResponseIsNamed
# ported: WorkAfterResponseTests.lateTailIoDoesNotTurnAnEarlierFailureIntoALateFailure
def test_detached_task_logged_exception_after_response_is_reported_while_pre_response_is_not() -> None:
    journal = RuntimeJournal(sources=("http", "sql", "exception"))
    t0 = 1_700_000_000_000

    # Case A: logged exception in detached task 40 ms after response
    _offer_http_with_bounds(
        journal,
        "r-late-exc",
        "POST",
        "/late-exc",
        started_ms=t0,
        start_ns=1_000 * MS,
        response_ended_ns=1_010 * MS,
        call_ended_ns=1_011 * MS,
    )
    journal.offer(
        {
            "source": "exception",
            "requestId": "r-late-exc",
            "epochMillis": t0 + 50,
            "durationNanos": -1,
            "traceId": None,
            "thread": "t",
            "exceptionClass": "builtins.RuntimeError",
            "logged": True,
        }
    )

    # Case B: logged exception before response, then non-failing read in detached task after response
    _offer_http_with_bounds(
        journal,
        "r-pre-exc-late-io",
        "POST",
        "/pre-exc-late-io",
        started_ms=t0,
        start_ns=2_000 * MS,
        response_ended_ns=2_010 * MS,
        call_ended_ns=2_011 * MS,
    )
    journal.offer(
        {
            "source": "exception",
            "requestId": "r-pre-exc-late-io",
            "epochMillis": t0 + 5,
            "durationNanos": -1,
            "traceId": None,
            "thread": "t",
            "exceptionClass": "builtins.ValueError",
            "logged": True,
        }
    )
    _offer_sql(journal, "r-pre-exc-late-io", "SELECT id FROM items", completed_ns=2_030 * MS, duration_ns=2 * MS)

    # Case C: logged exception before response and no after-response work
    _offer_http_with_bounds(
        journal,
        "r-pre-only",
        "POST",
        "/pre-only",
        started_ms=t0,
        start_ns=3_000 * MS,
        response_ended_ns=3_010 * MS,
        call_ended_ns=3_011 * MS,
    )
    journal.offer(
        {
            "source": "exception",
            "requestId": "r-pre-only",
            "epochMillis": t0 + 5,
            "durationNanos": -1,
            "traceId": None,
            "thread": "t",
            "exceptionClass": "builtins.ValueError",
            "logged": True,
        }
    )

    service = InsightsService(journal)
    by_subject = {row["subject"]: row for row in _observations(service.report())}
    assert set(by_subject) == {"POST /late-exc", "POST /pre-exc-late-io"}

    exc_row = by_subject["POST /late-exc"]
    assert exc_row["listed"] is True
    assert "failed after the response" in str(exc_row["sentence"])
    assert "RuntimeError" in str(exc_row["sentence"])
    exc_detail = service.insight(str(exc_row["id"]))
    assert exc_detail["rows"][0]["cells"][1] == "detached task"
    assert exc_detail["rows"][0]["cells"][3] == "failed: RuntimeError"
    assert exc_detail["rows"][0]["cells"][4] == "unknown"

    tail_row = by_subject["POST /pre-exc-late-io"]
    assert tail_row["listed"] is False
    assert "failed after the response" not in str(tail_row["sentence"])
    tail_detail = service.insight(str(tail_row["id"]))
    assert tail_detail["rows"][0]["cells"][3] == "completed"


def test_unmatched_and_unplaced_detached_task_work_is_counted_as_unknown() -> None:
    # Case A: detached task SQL carries a requestId whose HTTP event is missing from the journal
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_http_with_bounds(journal, "r-kept", "GET", "/kept")
    _offer_sql(journal, "r-evicted", "INSERT INTO items (name) VALUES (?)", completed_ns=2_000 * MS, duration_ns=3 * MS)
    report = InsightsService(journal).report()
    check = _check(report)
    assert check["status"] == "EVALUATED"
    assert _observations(report) == []
    assert check["reason"] is not None
    assert "1 recorded event" in str(check["reason"])
    assert "not known" in str(check["reason"])

    # Case B: only unmatched SQL with requestId (no retained HTTP event) -> INSUFFICIENT + unknown reason
    only_orphan = RuntimeJournal(sources=("http", "sql"))
    _offer_sql(only_orphan, "r-gone", "SELECT id FROM items", completed_ns=2_000 * MS, duration_ns=2 * MS)
    orphan_check = _check(InsightsService(only_orphan).report())
    assert orphan_check["status"] == "INSUFFICIENT"
    assert "1 recorded event" in str(orphan_check["reason"])
    assert "not known" in str(orphan_check["reason"])

    # Case C: retained HTTP event has responseEndedAt, but SQL event lacks monotonic timestamps
    missing_ts = RuntimeJournal(sources=("http", "sql"))
    _offer_http_with_bounds(missing_ts, "r-no-ts", "GET", "/no-ts")
    missing_ts.offer(
        {
            "source": "sql",
            "requestId": "r-no-ts",
            "sql": "SELECT id FROM items",
            "provenance": "EXECUTION",
            "durationNanos": 2 * MS,
            "failed": False,
        }
    )
    missing_check = _check(InsightsService(missing_ts).report())
    assert missing_check["status"] == "EVALUATED"
    assert "monotonic timestamp" in str(missing_check["reason"])
    assert "not known" in str(missing_check["reason"])

    # Case D: non-request SQL (requestId=None) and tail-rescued unsampled HTTP do not create false unknown counts
    clean = RuntimeJournal(sources=("http", "sql"))
    _offer_http_with_bounds(clean, "r-ok", "GET", "/ok")
    _offer_http_with_bounds(clean, "r-rescued", "GET", "/ok", children_sampled=False)
    clean.offer(
        {
            "source": "sql",
            "requestId": None,
            "sql": "SELECT 1",
            "provenance": "EXECUTION",
            "completedNanos": 500 * MS,
            "durationNanos": 1 * MS,
            "failed": False,
        }
    )
    clean_check = _check(InsightsService(clean).report())
    assert clean_check["status"] == "EVALUATED"
    assert clean_check["eligibleRequests"] == 1
    assert "not known" not in str(clean_check["reason"] or "")
    assert "matched" not in str(clean_check["reason"] or "")


def test_evaluate_scales_linearly_with_many_statements_and_transactions() -> None:
    journal = RuntimeJournal(max_events=10_000, max_bytes=10_000_000, sources=("http", "sql", "transaction"))
    _offer_http_with_bounds(
        journal,
        "r-large",
        "POST",
        "/bulk",
        start_ns=1_000 * MS,
        response_ended_ns=5_000 * MS,
        call_ended_ns=5_001 * MS,
    )
    for i in range(4_000):
        _offer_sql(
            journal,
            "r-large",
            "INSERT INTO items (name) VALUES (?)" if i % 40 == 0 else "SELECT id FROM items",
            completed_ns=(1_000 + i) * MS,
            duration_ns=100_000,
        )
    for i in range(400):
        _offer_tx(journal, "r-large", start_ns=(1_000 + i * 10) * MS, duration_ns=5 * MS, rolled_back=False)
    _offer_sql(journal, "r-large", "INSERT INTO items (name) VALUES (?)", completed_ns=5_050 * MS, duration_ns=2 * MS)

    started = time.perf_counter()
    found = _observations(InsightsService(journal).report())
    elapsed = time.perf_counter() - started
    assert len(found) == 1
    assert found[0]["subject"] == "POST /bulk"
    assert found[0]["listed"] is True
    assert elapsed < 5.0


def test_yield_dependency_with_function_scope_closes_before_response_and_is_not_reported(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        session = orm.Session(engine)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    dep = Depends(get_db, scope="function") if "scope" in inspect.signature(Depends).parameters else Depends(get_db)

    @app.post("/commit-before-response")
    def commit_before_response(db: Any = dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=60, name="before-response"))
        return {"ok": True}

    @app.post("/fail-before-response")
    def fail_before_response(db: Any = dep) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=1, name="dup-before-response"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.post("/commit-before-response").status_code == 200
        assert client.post("/fail-before-response").status_code == 500
        report = insights_service(handle.context).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []
    finally:
        handle.uninstall_capture()
