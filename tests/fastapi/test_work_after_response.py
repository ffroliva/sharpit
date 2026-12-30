"""FastAPI integration and journal tests for the ``work-after-response`` Runtime Insights check."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import smtplib
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from packaging.version import Version
from starlette.background import BackgroundTask

import fastapi
from fastapi import BackgroundTasks, Depends, FastAPI, Response
from sharpit import install
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.traces import span_buffer
from sharpit.engine.capture.transaction_journal import event_packet as tx_packet
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.masking import Exposure, Masker
from sharpit.fastapi import capture as capture_module

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")

pytestmark = pytest.mark.needs_sqlalchemy

MS = 1_000_000
KIND = "work-after-response"
# Measured: FastAPI 0.117.1 runs the exit of a ``yield`` dependency before the response, 0.118.0 after background tasks.
EXITS_AFTER_RESPONSE = Version(fastapi.__version__) >= Version("0.118")
EXIT_LABEL = "yield dependency exit"
IN_CALL_LABEL = "BackgroundTasks or middleware"
DETACHED_LABEL = "detached task"
EPOCH_MS = 1_700_000_000_000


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


@contextlib.contextmanager
def _installed(app: FastAPI, *engines: Any, **options: Any) -> Iterator[Any]:
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=list(engines), **options)
    try:
        yield handle.context
    finally:
        handle.uninstall_capture()


def _reported(service: InsightsService) -> dict[str, tuple[dict[str, Any], list[list[str]]]]:
    """Each reported route with its observation and the cells of its rows."""
    return {
        str(row["subject"]): (row, [r["cells"] for r in service.insight(str(row["id"]))["rows"]])
        for row in _observations(service.report())
    }


def _offer_request(
    journal: RuntimeJournal,
    request_id: str,
    *,
    ended: int = 30,
    returned: int = 31,
    exited: int | None = None,
    sampled: bool = True,
    error: str | None = None,
    origin: str | None = None,
) -> None:
    """The http event of ``GET /<request id>``, begun at 0 ms; every time is in milliseconds."""
    info = RequestInfo(
        request_id, "ctx", "GET", f"/{request_id}", None, 0, ended * MS, sampled=sampled, response_ended_ns=ended * MS,
        call_ended_ns=returned * MS, dependency_exit_ns=None if exited is None else exited * MS,
        after_response_error=error, after_response_error_origin=origin,
    )  # fmt: skip
    journal.offer(http_event(info, [], EPOCH_MS * MS, 200, info.path))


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


def _write_item(engine: Any, item_id: int) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(f"INSERT INTO items VALUES ({item_id}, 'item {item_id}')")


def _deferred_fk_engine(path: Path) -> Any:
    """An engine whose ``child`` rows are checked by COMMIT, so a commit can fail after every statement succeeded."""
    engine = sa.create_engine(f"sqlite:///{path}")
    sa.event.listen(engine, "connect", lambda dbapi, _record: dbapi.execute("PRAGMA foreign_keys = ON"))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE child (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES parent(id) "
            "DEFERRABLE INITIALLY DEFERRED)"
        )
    return engine


# ported: WorkAfterResponseTests.workStillRunningAfterTheResponseThatRanSqlIsReportedFromOneRequest
def test_background_task_sql_is_reported_with_route_statement_count_and_time(engine: Any) -> None:
    app = FastAPI()

    def run_audit_queries() -> None:
        with engine.connect() as conn:
            for _ in range(3):
                conn.exec_driver_sql("SELECT id FROM items").fetchall()

    @app.get("/orders")
    def orders(tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(run_audit_queries)

    with _installed(app, engine) as ctx:
        assert TestClient(app).get("/orders").status_code == 200
        row, cells = _reported(insights_service(ctx))["GET /orders"]
        start = "`GET /orders` ran work after the response in `BackgroundTasks` or middleware in 1 of 1 request (3 SQL "
        assert row["sentence"].startswith(start + "statements, ")
        assert row["sentence"].endswith(" ms after the response).")
        assert (row["status"], row["affected"], row["eligible"], row["listed"]) == ("OBSERVED", 1, 1, True)
        assert [c[1:4] for c in cells] == [[IN_CALL_LABEL, "3 SQL statements", "no failure recorded"]]
        assert cells[0][4].endswith(" ms")


# ported: WorkAfterResponseTests.fastReadOnlyFireAndForgetTaskIsUnlistedWhileSignificantOrFailedStaysListed
@pytest.mark.parametrize(
    ("sql", "statements", "nanos", "listed"),
    [
        ("SELECT 1", 1, 50 * MS - 1, False),
        ("SELECT 1", 1, 50 * MS, True),
        ("SELECT 1", 2, MS, False),
        ("SELECT 1", 3, MS, True),
        ("INSERT INTO items VALUES (?)", 1, MS, True),
    ],
)
def test_only_fifty_ms_three_statements_or_a_write_is_listed(
    sql: str, statements: int, nanos: int, listed: bool
) -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_request(journal, "work", returned=200)
    for i in range(statements):
        _offer_sql(journal, "work", sql, completed_ns=(100 + 5 * i) * MS, duration_ns=nanos)
    row, _ = _reported(InsightsService(journal))["GET /work"]
    assert row["status"] == "OBSERVED"
    assert row["listed"] is listed
    assert row["unlistedReason"] == (None if listed else listing.ON_REQUEST)


# ported: WorkAfterResponseTests.theCounterexampleThatWaitsForItsWorkIsNotReported
# ported: WorkAfterResponseTests.aBodyCompletedBeforeTheResponseDoesNotCountItsEarlierSql
# ported: WorkAfterResponseTests.aLibraryHandoffThatRecordedNothingIsNeverCounted
def test_sql_before_the_response_and_a_task_that_records_nothing_are_not_reported(engine: Any) -> None:
    app = FastAPI()
    ran: list[bool] = []

    @app.get("/waits")
    def waits(tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
        _write_item(engine, 2)
        tasks.add_task(ran.append, True)

    with _installed(app, engine) as ctx:
        assert TestClient(app).get("/waits").status_code == 200
        assert ran == [True]
        report = insights_service(ctx).report()
        assert _observations(report) == []
        assert _check(report)["status"] == "EVALUATED"


def _ai_call(status: str) -> Any:
    """The ended span of one AI call, as an OpenTelemetry instrumentation hands it over."""
    now = time.time_ns()
    return SimpleNamespace(
        context=SimpleNamespace(trace_id=1, span_id=2),
        kind=SimpleNamespace(name="CLIENT"),
        name="chat",
        start_time=now - MS,
        end_time=now,
        status=SimpleNamespace(status_code=SimpleNamespace(name=status)),
        attributes={"gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-test"},
    )


# ported: WorkAfterResponseTests.itReadsRestCallsAsWork
def test_an_email_and_an_ai_call_after_the_response_are_work_and_only_the_failed_call_is_an_error() -> None:
    app = FastAPI()
    with _installed(app, email_dev_trap=True) as ctx:

        def send_receipt() -> None:
            with smtplib.SMTP("mail.invalid") as client:  # the development trap opens no socket
                client.sendmail("app@example.com", ["user@example.com"], "Subject: receipt\r\n\r\nthanks")

        @app.get("/email")
        def email(tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
            tasks.add_task(send_receipt)

        @app.get("/ai/{status}")
        def ai(status: str, tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
            tasks.add_task(lambda: span_buffer(ctx).add(_ai_call(status)))

        client = TestClient(app)
        assert [client.get(path).status_code for path in ("/email", "/ai/OK", "/ai/ERROR")] == [200] * 3
        found = _reported(insights_service(ctx))
        assert found["GET /email"][0]["listed"] is True
        assert [c[1:] for c in found["GET /email"][1]] == [[IN_CALL_LABEL, "1 email", "no failure recorded", "unknown"]]
        outcomes = {c[3] for c in found["GET /ai/{status}"][1]}
        assert outcomes == {"no failure recorded", "recorded an error: a failed AI call"}
        assert {c[2] for c in found["GET /ai/{status}"][1]} == {"1 AI call"}


def test_an_outbound_call_after_the_response_is_counted_up_to_its_head() -> None:
    app = FastAPI()

    def notify() -> None:
        with httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(503))) as client:
            client.get("https://api.example.test/notify")

    @app.get("/notify")
    def handler(tasks: BackgroundTasks) -> dict[str, bool]:
        tasks.add_task(notify)
        return {"ok": True}

    ctx = install(app, enabled="ON", show_banner=False, config_scan=False).context
    with TestClient(app) as client:
        assert client.get("/notify").status_code == 200
        found = _reported(insights_service(ctx))
    assert list(found) == ["GET /notify"]
    assert [cell[2] for cell in found["GET /notify"][1]] == ["1 REST call"]
    assert any("up to the head of the response" in text for text in found["GET /notify"][0]["limitations"])


@pytest.mark.parametrize("source", ["rest-client", "messaging"])
def test_the_check_says_that_calls_and_messages_which_nothing_records_are_not_counted(source: str) -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_request(journal, "plain")
    check = _check(InsightsService(journal).report())
    assert check["status"] == "EVALUATED"
    assert f"Without the {source} source, which the runtime journal does not record" in str(check["reason"])


def test_withheld_request_ids_make_the_check_not_applicable() -> None:
    journal = RuntimeJournal(sources=("http", "sql"), masker=Masker(Exposure.METADATA_ONLY, True))
    _offer_request(journal, "r1")
    check = _check(InsightsService(journal).report())
    assert check["status"] == "NOT_APPLICABLE"
    assert "METADATA_ONLY" in check["reason"]


def test_a_yield_exit_is_named_apart_from_background_tasks(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session
            session.commit()

    def read() -> None:
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT id FROM items").fetchall()

    dep = Depends(get_db)

    @app.post("/both")
    def both(tasks: BackgroundTasks, db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="written by the exit"))
        tasks.add_task(read)

    with _installed(app, engine) as ctx:
        assert TestClient(app).post("/both").status_code == 200
        row, cells = _reported(insights_service(ctx))["POST /both"]
        background = [IN_CALL_LABEL, "1 SQL statement", "no failure recorded"]
        exit_row = [EXIT_LABEL, "1 SQL statement, 1 commit", "unknown"]
        assert [c[1:4] for c in cells] == ([background, exit_row] if EXITS_AFTER_RESPONSE else [background])
        assert ("in a `yield` dependency exit" in row["sentence"]) is EXITS_AFTER_RESPONSE
        assert any('scope="function"' in tip for tip in row["whatToCheck"]) is EXITS_AFTER_RESPONSE


def test_a_commit_that_fails_in_a_yield_exit_after_a_200_is_reported_from_one_request(tmp_path: Path) -> None:
    fk_engine = _deferred_fk_engine(tmp_path / "fk.db")
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(fk_engine) as session:
            yield session
            try:
                session.commit()
            except Exception:
                session.rollback()
                raise

    dep = Depends(get_db)

    @app.post("/child")
    def child(db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("INSERT INTO child VALUES (1, 999)"))

    try:
        with _installed(app, fk_engine) as ctx:
            status = TestClient(app, raise_server_exceptions=False).post("/child").status_code
            assert status == (200 if EXITS_AFTER_RESPONSE else 500)
            with fk_engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT COUNT(*) FROM child").scalar() == 0
            found = _reported(insights_service(ctx))
            if not EXITS_AFTER_RESPONSE:
                assert found == {}
                return
            row, cells = found["POST /child"]
            failed = "1 yield dependency exit failed after a 2xx response was sent (IntegrityError)."
            assert row["sentence"].endswith(failed)
            assert (row["listed"], row["affected"]) == (True, 1)
            assert [c[1:4] for c in cells] == [[EXIT_LABEL, "1 commit", "failed: IntegrityError"]]
    finally:
        fk_engine.dispose()


def test_closing_a_session_or_connection_after_the_response_is_not_work(engine: Any) -> None:
    app = FastAPI()

    def closed_session() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session

    def committed_session() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session
            session.commit()

    def closed_connection() -> Iterator[Any]:
        with engine.connect() as conn:
            yield conn

    closed, committed, connection = Depends(closed_session), Depends(committed_session), Depends(closed_connection)

    def read(db: Any) -> None:
        db.execute(sa.text("SELECT id FROM items")).fetchall()

    @app.get("/close")
    def close(db: Any = closed) -> None:  # pyright: ignore[reportUnusedFunction]
        read(db)

    app.get("/connection")(lambda conn=connection: read(conn))

    @app.get("/read-commit")
    def read_commit(db: Any = committed) -> None:  # pyright: ignore[reportUnusedFunction]
        read(db)

    @app.post("/commit-in-handler")
    def commit_in_handler(db: Any = closed) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="in the handler"))
        db.commit()

    @app.post("/failed-write")
    def failed_write(db: Any = committed) -> None:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(sa.exc.IntegrityError), db.begin_nested():
            db.execute(sa.text("INSERT INTO items VALUES (1, 'a duplicate')"))

    @app.post("/write")
    def write(db: Any = committed) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=3, name="in the exit"))

    with _installed(app, engine) as ctx:
        client = TestClient(app)
        statuses = [client.get(path).status_code for path in ("/close", "/connection", "/read-commit")]
        statuses += [client.post(path).status_code for path in ("/commit-in-handler", "/failed-write", "/write")]
        assert statuses == [200] * 6
        assert list(_reported(insights_service(ctx))) == (["POST /write"] if EXITS_AFTER_RESPONSE else [])


def test_closing_a_session_whose_statement_failed_before_the_response_is_not_a_later_failure(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session

    dep = Depends(get_db)

    @app.post("/handled")
    def handled(db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(sa.exc.IntegrityError):
            db.execute(sa.text("INSERT INTO items VALUES (1, 'a duplicate')"))

    with _installed(app, engine) as ctx:
        assert TestClient(app).post("/handled").status_code == 200
        assert _reported(insights_service(ctx)) == {}


@pytest.mark.skipif("scope" not in inspect.signature(Depends).parameters, reason="FastAPI before 0.121 has no scope")
def test_a_function_scoped_yield_exit_runs_before_the_response(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session
            session.commit()

    function_scope, request_scope = Depends(get_db, scope="function"), Depends(get_db)

    @app.post("/before")
    def before(db: Any = function_scope) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="before the response"))

    @app.post("/after")
    def after(db: Any = request_scope) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=3, name="after the response"))

    with _installed(app, engine) as ctx:
        client = TestClient(app)
        assert [client.post(path).status_code for path in ("/before", "/after")] == [200, 200]
        assert list(_reported(insights_service(ctx))) == ["POST /after"]


# ported: WorkAfterResponseTests.aFastTaskStartingLongAfterTheResponseIsReported
# ported: WorkAfterResponseTests.anUnmarkedLateTaskUsesTheActualResponseBoundaryNotItsStart
def test_a_detached_task_that_starts_long_after_the_response_counts_only_its_own_time() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_request(journal, "late")
    _offer_sql(journal, "late", "INSERT INTO items VALUES (?)", completed_ns=1_202 * MS, duration_ns=2 * MS)
    row, cells = _reported(InsightsService(journal))["GET /late"]
    assert row["listed"] is True
    assert [c[1:] for c in cells] == [[DETACHED_LABEL, "1 SQL statement", "no failure recorded", "2.0 ms"]]


# ported: WorkAfterResponseTests.lateTailIoDoesNotTurnAnEarlierFailureIntoALateFailure
# ported: WorkAfterResponseTests.dependentWorkAfterBodyCompletionIsStillReported
# ported: WorkAfterResponseTests.aQueryEndingWithinTheTimestampsPrecisionOfTheResponseIsNotReported
def test_a_logged_exception_counts_only_when_it_is_later_than_the_clock_precision_of_the_response() -> None:
    journal = RuntimeJournal(sources=("http", "sql", "exception"))
    for request_id, at in (("before", 5), ("within-precision", 32), ("after", 33)):
        _offer_request(journal, request_id, returned=33)
        exc = {"source": "exception", "requestId": request_id, "epochMillis": EPOCH_MS + at, "logged": True}
        journal.offer({**exc, "exceptionClass": "builtins.ValueError"})
    _offer_sql(journal, "before", "SELECT 1", completed_ns=50 * MS)
    found = _reported(InsightsService(journal))
    assert set(found) == {"GET /before", "GET /after"}
    assert found["GET /before"][1][0][1:4] == [DETACHED_LABEL, "1 SQL statement", "no failure recorded"]
    error = "recorded an error: ValueError"
    assert found["GET /after"][1][0][1:] == [IN_CALL_LABEL, "nothing recorded", error, "unknown"]


def test_an_event_that_cannot_be_placed_in_time_is_unknown_and_work_outside_requests_is_not() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_request(journal, "kept")
    untimed = {"source": "sql", "sql": "SELECT 1", "provenance": "EXECUTION", "failed": False}
    journal.offer({**untimed, "requestId": "kept"})
    journal.offer({**untimed, "requestId": None})
    check = _check(InsightsService(journal).report())
    assert (check["status"], check["eligibleRequests"]) == ("EVALUATED", 1)
    assert "not known of 1 recorded event that has not ended or has no monotonic time." in check["reason"]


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

    with _installed(app, engine) as ctx:
        client = TestClient(app)
        resp = client.get("/stream")
        assert resp.status_code == 200
        assert resp.content == b"chunk-1\nchunk-2\nchunk-3\n"
        report = insights_service(ctx).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []

        # Positive control: a BackgroundTask attached to a StreamingResponse still runs after the final chunk
        bg_resp = client.get("/stream-bg")
        assert bg_resp.status_code == 200
        found = _observations(insights_service(ctx).report())
        assert [row["subject"] for row in found] == ["GET /stream-bg"]
        assert found[0]["listed"] is True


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

    scope = _http_scope("GET", path)
    with pytest.raises(ConnectionResetError):
        await app(scope, _recv_empty, send_broken)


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
    with _installed(app, engine) as ctx:

        async def _run_disconnects() -> None:
            await _run_mid_stream_disconnect(app, "/stream-disconnect")
            await _run_broken_final_send(app, "/send-fails")
            await app(_http_scope("GET", "/raw-disconnect"), _recv_disconnect, _send_noop)

        asyncio.run(_run_disconnects())
        journal = ctx.capture.journal
        assert journal is not None
        http_events = journal.records("http")
        assert len(http_events) == 3
        for event in http_events:
            assert event["responseEndedAt"] is None
        assert _observations(insights_service(ctx).report()) == []

        # Positive control: a completed request with BackgroundTasks SQL is still reported
        assert TestClient(app).get("/normal-bg-control").status_code == 200
        found = _observations(insights_service(ctx).report())
        assert [row["subject"] for row in found] == ["GET /normal-bg-control"]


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
    with _installed(app, engine) as ctx:
        client = TestClient(app)
        assert client.head("/head-sql").status_code == 200
        assert client.head("/head-stream").status_code == 200
        assert client.get("/not-modified").status_code == 304

        async def _run_raw() -> None:
            await app(_http_scope("GET", "/raw-304"), _recv_empty, _send_noop)
            await app(_http_scope("HEAD", "/raw-head"), _recv_empty, _send_noop)

        asyncio.run(_run_raw())
        journal = ctx.capture.journal
        assert journal is not None
        by_path = {event["path"]: event for event in journal.records("http")}
        assert by_path["/raw-304"]["responseEndedAt"] is None
        assert by_path["/raw-head"]["responseEndedAt"] is None
        report = insights_service(ctx).report()
        assert _check(report)["status"] == "EVALUATED"
        assert _observations(report) == []

        # Positive control: genuine BackgroundTasks write after a 304 response is still reported
        assert client.get("/not-modified-bg").status_code == 304
        found = _observations(insights_service(ctx).report())
        assert [row["subject"] for row in found] == ["GET /not-modified-bg"]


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

    with _installed(app, engine) as ctx:

        async def _run() -> None:
            await app(_http_scope("POST", "/detached-write"), _recv_empty, _send_noop)
            await app(_http_scope("POST", "/awaited-task"), _recv_empty, _send_noop)
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=5.0)

        asyncio.run(_run())
        journal = ctx.capture.journal
        assert journal is not None
        by_path = {event["path"]: event for event in journal.records("http")}
        detached_http = by_path["/detached-write"]
        detached_sql = [s for s in journal.records("sql") if s.get("requestId") == detached_http["requestId"]]
        assert len(detached_sql) == 1
        assert int(str(detached_sql[0]["completedNanos"])) > int(str(detached_http["callEndedAt"]))

        service = insights_service(ctx)
        found = _reported(service)
        assert list(found) == ["POST /detached-write"]
        row, cells = found["POST /detached-write"]
        assert row["listed"] is True
        assert "in a task or thread it started (`create_task`)" in row["sentence"]
        assert [c[1:4] for c in cells] == [[DETACHED_LABEL, "1 SQL statement, 1 commit", "unknown"]]


def test_a_commit_after_the_response_has_an_unknown_outcome_because_a_caught_failure_leaves_no_trace(
    tmp_path: Path,
) -> None:
    fk_engine = _deferred_fk_engine(tmp_path / "fk.db")
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(fk_engine) as session:
            yield session
            try:
                session.commit()
            except sa.exc.IntegrityError:
                session.rollback()

    dep = Depends(get_db)

    @app.post("/child/{parent}")
    def child(parent: int, db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("INSERT INTO child (pid) VALUES (:parent)"), {"parent": parent})

    with fk_engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO parent VALUES (1)")
    try:
        with _installed(app, fk_engine) as ctx:
            client = TestClient(app)
            assert client.post("/child/999").status_code == 200  # the foreign key fails at COMMIT
            assert client.post("/child/1").status_code == 200
            with fk_engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT COUNT(*) FROM child").scalar() == 1
            found = _reported(insights_service(ctx))
            if not EXITS_AFTER_RESPONSE:
                assert found == {}
                return
            row, cells = found["POST /child/{parent}"]
            assert [c[1:4] for c in cells] == [[EXIT_LABEL, "1 commit", "unknown"]] * 2
            assert row["listed"] is True
            assert any("outcome of a commit" in text for text in row["limitations"])
    finally:
        fk_engine.dispose()


def _sub_application(*, status: int) -> FastAPI:
    """An application whose own error middleware answers the handler's exception and raises it again."""
    sub = FastAPI()

    @sub.get("/boom")
    def boom() -> None:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError("before the response")

    @sub.exception_handler(Exception)
    async def answer(_request: Any, _exc: Exception) -> Response:  # pyright: ignore[reportUnusedFunction]
        return Response(status_code=status)

    return sub


def _answers_and_raises(status: int) -> _RawAsgi:
    """An application of the host's own that answers its exception and raises it again."""

    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        try:
            raise RuntimeError("before the response")
        except RuntimeError:
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            raise

    return _RawAsgi(app)


def _failing_background_app(status: int = 200, **options: Any) -> FastAPI:
    app = FastAPI(**options)

    def fail() -> None:
        raise RuntimeError("after the response")

    @app.get("/background")
    def background(tasks: BackgroundTasks) -> Response:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(fail)
        return Response(status_code=status)

    return app


# ported: WorkAfterResponseTests.aBodyThatFailedBeforeTheResponseIsNotALateFailure
@pytest.mark.parametrize("path", ["/sub/boom", "/own"])
def test_an_exception_that_the_response_answered_did_not_happen_after_it(path: str, engine: Any) -> None:
    app = _failing_background_app(409)
    app.mount("/sub", _sub_application(status=400))
    app.add_route("/own", _answers_and_raises(400), methods=["GET"])
    with _installed(app, engine) as ctx:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.get(path).status_code == 400
        assert client.get("/background").status_code == 409  # the genuine case: an error answer, then a failure
        assert list(_reported(insights_service(ctx))) == ["GET /background"]


@pytest.mark.parametrize(("path", "status"), [("/own", 500), ("/sub/boom", 400)])
def test_an_exception_answered_from_another_task_is_not_called_later_work(path: str, status: int, engine: Any) -> None:
    app = FastAPI()
    app.mount("/sub", _sub_application(status=400))
    app.add_route("/own", _answers_and_raises(500), methods=["GET"])

    @app.middleware("http")
    async def forward(request: Any, call_next: Any) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await call_next(request)

    @app.get("/write")
    def write(tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(_write_item, engine, 7)

    with _installed(app, engine) as ctx:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.get(path).status_code == status
        # the genuine case is a write: behind this middleware Starlette 0.44 loses an exception of the task
        assert client.get("/write").status_code == 200
        assert list(_reported(insights_service(ctx))) == ["GET /write"]


# ported: WorkAfterResponseTests.aFailureAfterTheResponseIsNamed
def test_a_background_task_that_raises_is_a_failure_after_the_response(engine: Any) -> None:
    app = _failing_background_app()
    with _installed(app, engine) as ctx:
        TestClient(app, raise_server_exceptions=False).get("/background")
        row, cells = _reported(insights_service(ctx))["GET /background"]
        assert row["sentence"].endswith(", and 1 failure after the response (RuntimeError).")
        assert row["listed"] is True
        assert [c[1:] for c in cells] == [[IN_CALL_LABEL, "nothing recorded", "failed: RuntimeError", "unknown"]]


# ported: WorkAfterResponseTests.aHandoffStartingPastMaxHandoffAfterItsRequestEndedIsNotItsWork
# ported: WorkAfterResponseTests.workRecordedPastTheHandoffDeadlineIsNotAttributed
def test_work_started_more_than_five_minutes_after_the_request_ended_is_unknown_not_its_own() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    limit = 31 + 5 * 60 * 1_000
    _offer_request(journal, "worker")
    _offer_sql(journal, "worker", "INSERT INTO jobs VALUES (?)", completed_ns=(limit + 3) * MS, duration_ns=2 * MS)
    _offer_request(journal, "in-time")
    _offer_sql(journal, "in-time", "INSERT INTO jobs VALUES (?)", completed_ns=(limit + 2) * MS, duration_ns=2 * MS)
    _offer_request(journal, "long-call", returned=limit * 2)  # inside the call, however long, it is the request's own
    _offer_sql(journal, "long-call", "INSERT INTO jobs VALUES (?)", completed_ns=(limit + 50) * MS)
    service = InsightsService(journal)
    assert set(_reported(service)) == {"GET /in-time", "GET /long-call"}
    reason = str(_check(service.report())["reason"])
    assert "1 recorded event that started more than 5 minutes after the request ended" in reason
    assert "is not known" in reason


def test_a_handled_sql_error_in_a_yield_exit_is_an_error_not_a_failed_commit(engine: Any) -> None:
    app = FastAPI()

    def audit() -> Iterator[None]:
        yield
        with contextlib.suppress(sa.exc.IntegrityError):
            _write_item(engine, 1)  # a duplicate of the seed
        _write_item(engine, 2)

    @app.get("/audit", dependencies=[Depends(audit)])
    def audited() -> None:  # pyright: ignore[reportUnusedFunction]
        return None

    with _installed(app, engine) as ctx:
        assert TestClient(app).get("/audit").status_code == 200
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM items").scalar() == 2
        found = _reported(insights_service(ctx))
        if not EXITS_AFTER_RESPONSE:
            assert found == {}
            return
        row, cells = found["GET /audit"]
        assert "failed" not in row["sentence"]
        assert row["listed"] is True
        assert "1 recorded error after the response (IntegrityError)" in row["sentence"]
        assert [c[1:4] for c in cells] == [
            [EXIT_LABEL, "2 SQL statements, 1 commit", "recorded an error: IntegrityError"]
        ]


def test_a_read_only_session_closed_after_an_audit_session_wrote_is_not_a_write_commit(engine: Any) -> None:
    app = FastAPI()

    def read_session() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session
            session.commit()

    dep = Depends(read_session)

    @app.get("/audited-read")
    async def audited_read(db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.execute(sa.text("SELECT id FROM items")).fetchall()
        _write_item(engine, 2)  # written and committed before the response, while the first session is open

    @app.get("/write")
    async def write(db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=3, name="in the session"))

    with _installed(app, engine) as ctx:
        client = TestClient(app)
        assert client.get("/audited-read").status_code == 200
        assert client.get("/write").status_code == 200  # the genuine case
        service = insights_service(ctx)
        assert list(_reported(service)) == (["GET /write"] if EXITS_AFTER_RESPONSE else [])
        reason = str(_check(service.report())["reason"])
        assert ("committed while another transaction was open at the same write" in reason) is EXITS_AFTER_RESPONSE


def test_a_write_that_only_one_of_two_overlapping_transactions_holds_is_its_commit() -> None:
    journal = RuntimeJournal(sources=("http", "sql", "transaction"))
    _offer_request(journal, "overlap", ended=30, exited=31, returned=40)
    _offer_sql(journal, "overlap", "INSERT INTO items VALUES (?)", completed_ns=5 * MS)
    _offer_tx(journal, "overlap", start_ns=2 * MS, duration_ns=34 * MS)  # holds the write, commits after the response
    _offer_tx(journal, "overlap", start_ns=10 * MS, duration_ns=5 * MS)
    _, cells = _reported(InsightsService(journal))["GET /overlap"]
    assert [c[1:] for c in cells] == [[EXIT_LABEL, "1 commit", "unknown", "5.0 ms"]]


def test_middleware_work_after_the_response_is_not_blamed_on_background_tasks_alone(engine: Any) -> None:
    app = FastAPI()

    class Audit:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await self.app(scope, receive, send)
            _write_item(engine, 2)

    app.add_middleware(Audit)

    @app.get("/plain")
    def plain() -> None:  # pyright: ignore[reportUnusedFunction]
        return None

    with _installed(app, engine) as ctx:
        assert TestClient(app).get("/plain").status_code == 200
        row, cells = _reported(insights_service(ctx))["GET /plain"]
        assert cells[0][1] == IN_CALL_LABEL
        assert "in `BackgroundTasks` or middleware" in row["sentence"]
        assert any("judged by when it ended" in text for text in row["limitations"])


def test_a_request_left_out_by_sampling_still_reports_its_failure_but_not_its_other_work() -> None:
    journal = RuntimeJournal(sources=("http", "sql", "transaction"))
    _offer_request(
        journal, "lost", sampled=False, exited=30, error="sqlalchemy.exc.IntegrityError", origin="yield-dependency"
    )
    _offer_request(journal, "lost-in-a-caught-commit", sampled=False, exited=30, returned=60)
    failed_commit = "sqlalchemy.exc.OperationalError"
    _offer_tx(journal, "lost-in-a-caught-commit", start_ns=5 * MS, duration_ns=35 * MS, failure_class=failed_commit)
    _offer_request(journal, "routine", sampled=False)
    _offer_sql(journal, "routine", "INSERT INTO items VALUES (?)", completed_ns=50 * MS)
    service = InsightsService(journal)
    found = _reported(service)
    assert set(found) == {"GET /lost", "GET /lost-in-a-caught-commit"}
    assert found["GET /lost-in-a-caught-commit"][1][0][1:4] == [
        EXIT_LABEL,
        "nothing recorded",
        "failed: OperationalError",
    ]
    assert found["GET /lost"][1][0][3] == "failed: IntegrityError"
    assert "1 yield dependency exit failed after a 2xx response was sent" in found["GET /lost"][0]["sentence"]
    caught = found["GET /lost-in-a-caught-commit"][0]["sentence"]
    assert caught.endswith(", and 1 failure after the response (OperationalError).")


def test_events_of_a_request_that_still_runs_are_not_said_to_have_lost_it() -> None:
    journal = RuntimeJournal(sources=("http", "sql"))
    _offer_request(journal, "done")
    _offer_sql(journal, "running", "SELECT 1", completed_ns=50 * MS)
    reason = str(_check(InsightsService(journal).report())["reason"])
    assert "1 recorded event of a request that is still running" in reason


def test_no_value_of_the_work_reaches_the_report(engine: Any) -> None:
    secret = "sk" + "_live_" + "a1B2" * 6
    app = FastAPI()

    def leak() -> None:
        with contextlib.suppress(sa.exc.OperationalError), engine.connect() as conn:
            conn.exec_driver_sql(f"SELECT * FROM missing WHERE token = '{secret}'")
        try:
            raise ValueError(secret)
        except ValueError:
            logging.getLogger("app.jobs").exception("job %s failed", secret)
        raise RuntimeError(secret)

    @app.get("/orders/{token}")
    def orders(token: str, tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(leak)

    with _installed(app, engine) as ctx:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.get(f"/orders/{secret}?token={secret}").status_code == 200
        service = insights_service(ctx)
        report = service.report()
        row = _observations(report)[0]
        assert "RuntimeError" in row["sentence"]
        assert secret not in json.dumps([report, service.insight(str(row["id"]))])


def test_a_commit_is_reported_when_its_write_ran_on_another_thread(engine: Any) -> None:
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(engine) as session:
            session.execute(sa.text("SELECT id FROM items")).fetchall()  # the transaction begins in a worker thread
            yield session
            session.commit()

    dep = Depends(get_db)

    @app.post("/write")
    async def write(db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="written on the event loop"))
        db.flush()

    with _installed(app, engine) as ctx:
        assert TestClient(app).post("/write").status_code == 200
        journal = ctx.capture.journal
        transaction = journal.records("transaction")[-1]
        insert = next(event for event in journal.records("sql") if "INSERT" in str(event["sql"]))
        assert insert["thread"] not in (transaction["thread"], transaction["endThread"])
        service = insights_service(ctx)
        assert "committed while" not in str(_check(service.report())["reason"])
        found = _reported(service)
        if not EXITS_AFTER_RESPONSE:
            assert found == {}
            return
        assert [c[1:4] for c in found["POST /write"][1]] == [[EXIT_LABEL, "1 commit", "unknown"]]


@pytest.mark.parametrize("path", ["/background", "/middleware"])
def test_a_failure_that_no_yield_exit_raised_is_not_given_to_one(path: str, engine: Any) -> None:
    def close_only() -> Iterator[None]:
        yield

    app = _failing_background_app(dependencies=[Depends(close_only)])

    @app.get("/middleware")
    def plain() -> None:  # pyright: ignore[reportUnusedFunction]
        return None

    def fail() -> None:
        raise RuntimeError("after the application returned")

    class FailsLate:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            async with contextlib.AsyncExitStack() as own:  # a stack like FastAPI's, with an exit that fails
                if scope["path"] == "/middleware":
                    own.callback(fail)
                await self.app(scope, receive, send)

    app.add_middleware(FailsLate)
    with _installed(app, engine) as ctx:
        assert TestClient(app, raise_server_exceptions=False).get(path).status_code == 200
        event = ctx.capture.journal.records("http")[-1]
        assert ("dependencyExitAt" in event) is EXITS_AFTER_RESPONSE  # an exit ran after the response, and did not fail
        row, cells = _reported(insights_service(ctx))[f"GET {path}"]
        assert "yield" not in row["sentence"]
        assert row["sentence"].endswith(", and 1 failure after the response (RuntimeError).")
        assert not any('scope="function"' in tip for tip in row["whatToCheck"])
        assert [c[1:4] for c in cells] == [[IN_CALL_LABEL, "nothing recorded", "failed: RuntimeError"]]


def test_an_exception_logged_after_a_5xx_response_is_unknown_because_the_response_may_be_about_it(engine: Any) -> None:
    app = FastAPI()
    app.mount("/sub", _sub_application(status=500))
    late = 0.02  # beyond the 2 ms that a wall clock can be off

    class LogsLate:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await self.app(scope, receive, send)
            except RuntimeError:
                await asyncio.sleep(late)
                logging.getLogger("app.errors").exception("request failed")

    app.add_middleware(LogsLate)

    def fail_and_log() -> None:
        time.sleep(late)
        try:
            raise ValueError("after the response")
        except ValueError:
            logging.getLogger("app.jobs").exception("job failed")

    @app.get("/logs")
    def logs(tasks: BackgroundTasks) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(fail_and_log)

    with _installed(app, engine) as ctx:
        client = TestClient(app)
        assert [client.get(path).status_code for path in ("/sub/boom", "/logs")] == [500, 200]
        service = insights_service(ctx)
        found = _reported(service)
        assert list(found) == ["GET /logs"]
        assert found["GET /logs"][1][0][3] == "recorded an error: ValueError"
        assert "1 recorded event of an exception logged after a 5xx response" in str(_check(service.report())["reason"])


def test_the_duration_ends_with_the_answer_when_the_client_had_left_before_it() -> None:
    app = FastAPI()
    answered: list[int] = []

    async def answers_anyway(_scope: Any, receive: Any, send: Any) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        answered.append(time.perf_counter_ns())

    app.add_route("/left", _RawAsgi(answers_anyway), methods=["GET"])
    with _installed(app) as ctx:
        asyncio.run(app(_http_scope("GET", "/left"), _recv_disconnect, _send_noop))
        (event,) = ctx.capture.journal.records("http")
        assert event["responseEndedAt"] is None
        assert event["startNanos"] + event["durationNanos"] <= answered[0]


@pytest.mark.parametrize(
    "point",
    [
        "the end of the response",
        pytest.param(
            "the first exit",
            marks=pytest.mark.skipif(not EXITS_AFTER_RESPONSE, reason="FastAPI before 0.118 runs no exit after it"),
        ),
    ],
)
def test_a_mark_that_fails_never_reaches_the_application(
    point: str, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken: list[bool] = []

    def clock() -> int:
        if broken:
            broken.clear()
            raise RuntimeError("the clock failed")
        return time.perf_counter_ns()

    monkeypatch.setattr(capture_module, "time", SimpleNamespace(time_ns=time.time_ns, perf_counter_ns=clock))
    app = FastAPI()

    def get_db() -> Iterator[Any]:
        with orm.Session(engine) as session:
            yield session
            session.commit()

    dep = Depends(get_db)

    @app.post("/write")
    def write(tasks: BackgroundTasks, db: Any = dep) -> None:  # pyright: ignore[reportUnusedFunction]
        db.add(_Item(id=2, name="written by the exit"))
        if point == "the first exit":
            tasks.add_task(broken.append, True)

    async def send(message: dict[str, Any]) -> None:
        if point == "the end of the response" and message["type"] == "http.response.body":
            broken.append(True)

    with _installed(app, engine) as ctx:
        result = asyncio.run(_outcome(app(_http_scope("POST", "/write"), _recv_empty, send)))
        assert result is None
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM items").scalar() == 2
        assert len(ctx.capture.journal.records("http")) == 1


async def _outcome(call: Any) -> Exception | None:
    try:
        await call
    except Exception as exc:  # noqa: BLE001 - whatever reached the application's caller
        return exc
    return None
