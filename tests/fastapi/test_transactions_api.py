from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.sqltext import Dialect

LOCAL = ("127.0.0.1", 50000)


def test_transaction_route_reports_committed_sqlite_with_loopback_client() -> None:
    sa = pytest.importorskip("sqlalchemy")
    app = FastAPI()
    engine = sa.create_engine("sqlite://")
    handle = install(app, enabled="ON", show_banner=False, engines=[engine])
    try:
        with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
            with engine.begin():
                pass
            response = client.get("/sharpit/api/transactions")
        assert response.status_code == 200, "the implemented transactions panel must expose its GET report route"
        report = response.json()
        assert report["available"] is True, "an installed recorder must make the transactions report available"
        assert report["entries"][0]["status"] == "COMMITTED", "a SQLAlchemy commit must appear in the report"
    finally:
        handle.uninstall_capture()
        engine.dispose()


# ported: TransactionsControllerSupportTests.traceReportsUnavailableWhenRecorderIsAbsent
def test_transactions_capture_when_sql_trace_is_disabled() -> None:
    sa = pytest.importorskip("sqlalchemy")
    app = FastAPI()
    engine = sa.create_engine("sqlite://")
    handle = install(app, enabled="ON", show_banner=False, engines=[engine], sql_trace_enabled=False)
    try:
        with engine.begin():
            pass
        report = handle.context.capture.transactions.report()
        assert report["totalCaptured"] == 1, "transactions must capture connection events while SQL Trace is off"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_real_sqlite_savepoint_rollback_then_outer_commit() -> None:
    sa = pytest.importorskip("sqlalchemy")
    app = FastAPI()
    engine = sa.create_engine("sqlite://")
    handle = install(app, enabled="ON", show_banner=False, engines=[engine])
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            nested = connection.begin_nested()
            nested.rollback()
            outer.commit()
        report = handle.context.capture.transactions.report()
        rows = report["entries"]
        outer_row = next(row for row in rows if row["parentId"] is None)
        child_row = next(row for row in rows if row["parentId"] is not None)
        assert child_row["propagation"] == "PARTICIPATING", "a savepoint must be a participating transaction"
        assert report["stats"]["nestedCount"] == 1, "a rolled-back savepoint must count as one nested transaction"
        assert child_row["status"] == "ROLLED_BACK", "rolling back a savepoint must close the child as rolled back"
        assert outer_row["status"] == "COMMITTED", "the outer transaction must still commit after savepoint rollback"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def _app(**options):
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, **options)
    return app, handle


def _client(app):
    return TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)


# ported: TransactionsControllerSupportTests.recordingTogglesWhenNoExplicitValueIsGiven
def test_transactions_recording_controls_and_clear() -> None:
    app, handle = _app()
    try:
        with _client(app) as client:
            initial = client.get("/sharpit/api/transactions").json()
            paused = client.post("/sharpit/api/transactions/recording", json={"enabled": None}).json()
            resumed = client.post("/sharpit/api/transactions/recording", json={"enabled": True}).json()
            cleared = client.post("/sharpit/api/transactions/clear").json()
        assert initial["capturing"] is True, "recording must start enabled by default"
        assert paused["capturing"] is False, "missing or null enabled must toggle recording"
        assert resumed["capturing"] is True, "an explicit enabled value must set recording"
        assert cleared["bufferSize"] == 200, "clear must preserve the configured transaction ring capacity"
    finally:
        handle.uninstall_capture()


# ported: TransactionsControllerSupportTests.traceReportsUnavailableWhenRecorderIsDisabled
def test_transactions_unavailable_when_disabled() -> None:
    app, handle = _app(transactions_enabled=False)
    try:
        response = _client(app).get("/sharpit/api/transactions")
        assert response.status_code == 200, "a disabled transaction recorder must still return its report"
        assert response.json()["available"] is False, "transactions_enabled false must make the report unavailable"
    finally:
        handle.uninstall_capture()


def test_transactions_alone_does_not_install_capture_middleware() -> None:
    from sharpit.fastapi.capture import CaptureMiddleware

    app = FastAPI()
    disabled = {
        panel: {"enabled": False}
        for panel in ("http-exchanges", "exceptions", "sql-trace", "activity", "security-logs")
    }
    handle = install(app, enabled="ON", show_banner=False, panels=disabled)
    try:
        classes = {entry.cls for entry in app.user_middleware}
        assert CaptureMiddleware not in classes, "transactions alone must not add request capture middleware"
    finally:
        handle.uninstall_capture()


def test_transactions_posts_are_blocked_by_global_read_only() -> None:
    app, handle = _app(read_only=True)
    try:
        response = _client(app).post("/sharpit/api/transactions/clear")
        assert response.status_code == 403, "read-only mode must reject transaction mutations"
    finally:
        handle.uninstall_capture()


def test_transactions_posts_are_blocked_by_panel_read_only() -> None:
    app, handle = _app(panels={"transactions": {"read_only": True}})
    try:
        response = _client(app).post("/sharpit/api/transactions/clear")
        assert response.status_code == 403, "transactions panel read-only must reject its action routes"
    finally:
        handle.uninstall_capture()


def test_recording_post_recursion_error_returns_400() -> None:
    app, handle = _app()
    deep_json = b'{"enabled":' + b"[" * 5000 + b"true" + b"]" * 5000 + b"}"
    try:
        response = _client(app).post("/sharpit/api/transactions/recording", content=deep_json)
        assert response.status_code == 400, "a recursively nested toggle body must be rejected with 400"
    finally:
        handle.uninstall_capture()


def test_transactions_mcp_exposes_only_the_read_tool() -> None:
    app, handle = _app(mcp_enabled="ON")
    try:
        with _client(app) as client:
            listing = client.post("/sharpit/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()[
                "result"
            ]["tools"]
            names = {tool["name"] for tool in listing}
            result = client.post(
                "/sharpit/api/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_transactions", "arguments": {}},
                },
            ).json()["result"]
        assert "get_transactions" in names, "MCP must expose the transactions read tool"
        assert "clear_transactions" not in names, "MCP must not expose the clear action"
        assert result["structuredContent"]["available"] is True, "the MCP read tool must return the cached report"
    finally:
        handle.uninstall_capture()


def test_uninstall_capture_removes_listeners() -> None:
    from sharpit.engine.capture.transactions import (
        tx_begin,
        tx_commit,
        tx_release_savepoint,
        tx_rollback,
        tx_rollback_savepoint,
        tx_savepoint,
    )

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    callbacks = {
        "begin": tx_begin,
        "commit": tx_commit,
        "rollback": tx_rollback,
        "savepoint": tx_savepoint,
        "rollback_savepoint": tx_rollback_savepoint,
        "release_savepoint": tx_release_savepoint,
    }
    before = {event: sa.event.contains(sa.engine.Engine, event, callback) for event, callback in callbacks.items()}
    handle = install(FastAPI(), enabled="ON", show_banner=False, engines=[engine])
    try:
        after_install = {
            event: sa.event.contains(sa.engine.Engine, event, callback) for event, callback in callbacks.items()
        }
        assert all(after_install.values()), "install must attach every transaction connection event"
        handle.uninstall_capture()
        after_uninstall = {
            event: sa.event.contains(sa.engine.Engine, event, callback) for event, callback in callbacks.items()
        }
        assert after_uninstall == before, "uninstall must restore the transaction listener state"
    finally:
        handle.uninstall_capture()
        engine.dispose()


@pytest.mark.asyncio
async def test_async_engine_transaction_recorded() -> None:
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    app = FastAPI()
    engine = create_async_engine("sqlite+aiosqlite://")
    handle = install(app, enabled="ON", show_banner=False, engines=[engine])
    try:
        async with engine.begin():
            pass
        with _client(app) as client:
            report = client.get("/sharpit/api/transactions").json()
        assert report["totalCaptured"] == 1, "AsyncEngine connection events must be captured through its sync engine"
        assert report["entries"][0]["status"] == "COMMITTED", "an async commit must close the transaction entry"
    finally:
        handle.uninstall_capture()
        await engine.dispose()


def test_transactions_capture_with_sql_trace_and_discovery_off() -> None:
    import gc

    sa = pytest.importorskip("sqlalchemy")
    from sharpit.engine import sqla
    from sharpit.engine.panels import PANELS

    implemented = {panel.id for panel in PANELS if panel.implemented}
    panels = {panel: {"enabled": False} for panel in sqla.DISCOVERY_PANELS if panel in implemented}
    gc.collect()  # drop contexts other tests left behind, so this app is the only one
    engine = sa.create_engine("sqlite://")
    handle = install(FastAPI(), enabled="ON", show_banner=False, sql_trace_enabled=False, panels=panels)
    try:
        with engine.begin():
            pass
        report = handle.context.capture.transactions.report()
    finally:
        handle.uninstall_capture()
        engine.dispose()
    assert report["totalCaptured"] == 1, "the only installed context must capture with SQL Trace and discovery off"


def test_report_golden_parity() -> None:
    from tests.golden import assert_parity

    sa = pytest.importorskip("sqlalchemy")
    app = FastAPI()
    engine = sa.create_engine("sqlite://")
    handle = install(app, enabled="ON", show_banner=False, engines=[engine])
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            connection.begin_nested().commit()
            outer.commit()
        with _client(app) as client:
            body = client.get("/sharpit/api/transactions").json()
    finally:
        handle.uninstall_capture()
        engine.dispose()
    assert_parity("transactions", "captured", body)


@pytest.fixture
def traced() -> Iterator[tuple[Any, Any, Callable[..., None]]]:
    """An app whose SQL Trace buffer holds 12 rows (3 in each reserve), its handle and a transaction runner."""
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    app, handle = _app(engines=[engine], sql_trace_max_entries=12, mcp_enabled="ON")

    def run(statements: int) -> None:
        with engine.begin() as connection:
            for _ in range(statements):
                connection.execute(sa.text("select 1"))

    app.get("/work")(lambda: run(3))
    app.state.engine = engine
    try:
        yield app, handle, run
    finally:
        handle.uninstall_capture()
        engine.dispose()


def _counts(app: Any) -> list[int | None]:
    """The statement count of each transaction, newest first."""
    return [entry["sqlStatementCount"] for entry in _client(app).get("/sharpit/api/transactions").json()["entries"]]


def test_a_statement_count_is_unknown_once_some_of_its_statements_left_the_buffer(traced):
    app, _, run = traced
    run(15)
    run(3)
    assert _counts(app) == [3, None]


def test_an_unknown_statement_count_is_null_over_mcp_and_the_command_line(traced):
    app, _, run = traced
    run(15)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_transactions", "arguments": {}},
    }
    client = _client(app)
    mcp = client.post("/sharpit/api/mcp", json=call).json()["result"]["structuredContent"]
    cli = client.post("/sharpit/api/cli/tools/get_transactions", json={}).json()
    assert mcp["entries"][0]["sqlStatementCount"] is None
    assert cli["entries"][0]["sqlStatementCount"] is None


def test_the_count_of_a_request_transaction_stays_exact_after_a_background_flood(traced):
    app, _, run = traced
    assert _client(app).get("/work").status_code == 200
    for _ in range(30):
        run(1)
    assert _counts(app)[-1] == 3


def test_the_statements_are_counted_once_at_completion_outside_the_transaction_lock(traced, monkeypatch):
    app, handle, _ = traced
    trace, recorder = handle.context.capture.sql_trace, handle.context.capture.transactions
    locked: list[bool] = []
    count = trace.count_for_connection

    def counted(connection_id: str | None, start_total: int) -> int | None:
        locked.append(recorder._lock._is_owned())
        return count(connection_id, start_total)

    monkeypatch.setattr(trace, "count_for_connection", counted)
    with app.state.engine.connect() as connection:
        with connection.begin():
            connection.exec_driver_sql("select 1")
            trace.record("select 2", duration_ns=1, thread="job", connection_id="other", dialect=Dialect.SQLITE)
        assert _counts(app) == [1]
        assert locked == [False]


def test_the_count_of_a_completed_transaction_never_changes(traced):
    app, _, run = traced
    run(3)
    for _ in range(30):
        run(1)
    assert _counts(app)[-1] == 3


def test_the_count_of_a_completed_transaction_survives_a_clear_of_the_sql_trace(traced):
    app, handle, run = traced
    run(3)
    run(0)
    handle.context.capture.sql_trace.clear()
    assert _counts(app) == [0, 3]


def test_a_statement_count_is_unknown_when_the_sql_trace_is_cleared_during_the_transaction(traced):
    app, handle, _ = traced
    with app.state.engine.begin() as connection:
        connection.exec_driver_sql("select 1")
        handle.context.capture.sql_trace.clear()
        connection.exec_driver_sql("select 1")
    assert _counts(app) == [None]


@pytest.mark.parametrize(
    "recording",
    [(True, False, True), (False, True, True), (True, True, False), (False, False, False)],
    ids=["paused and resumed", "resumed", "paused", "paused throughout"],
)
def test_a_statement_count_is_unknown_when_the_sql_trace_was_paused_during_the_transaction(traced, recording):
    """``recording`` is the state at the begin, for the second statement and at the end."""
    app, handle, _ = traced
    trace = handle.context.capture.sql_trace
    trace.set_recording(recording[0])
    with app.state.engine.begin() as connection:
        connection.exec_driver_sql("select 1")
        trace.set_recording(recording[1])
        connection.exec_driver_sql("select 1")
        trace.set_recording(recording[2])
    assert _counts(app) == [None]


def test_a_statement_count_is_known_when_the_sql_trace_was_paused_before_the_transaction(traced):
    app, handle, run = traced
    trace = handle.context.capture.sql_trace
    trace.set_recording(False)
    trace.set_recording(True)
    run(3)
    assert _counts(app) == [3]


def test_a_statement_count_is_known_once_a_sql_trace_that_started_paused_records() -> None:
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    app, handle = _app(engines=[engine], sql_trace_recording=False)
    try:
        handle.context.capture.sql_trace.set_recording(True)
        with engine.begin() as connection:
            connection.exec_driver_sql("select 1")
        assert _counts(app) == [1]
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_a_statement_stored_just_after_the_pause_does_not_make_a_skipped_one_count_as_none(traced, monkeypatch):
    """Another connection's statement passes the recording check, then the pause and a whole transaction happen."""
    app, handle, _ = traced
    trace = handle.context.capture.sql_trace
    output = trace._statement_output

    with app.state.engine.connect() as connection:

        def paused_meanwhile(sql: str, dialect: Dialect) -> Any:
            monkeypatch.setattr(trace, "_statement_output", output)
            trace.set_recording(False)
            transaction.append(connection.begin())
            return output(sql, dialect)

        transaction: list[Any] = []
        monkeypatch.setattr(trace, "_statement_output", paused_meanwhile)
        trace.record("select 2", duration_ns=1, thread="job", connection_id="other", dialect=Dialect.SQLITE)
        connection.exec_driver_sql("select 1")
        transaction[0].commit()
    assert _counts(app) == [None]


class _Interleaved:
    """A lock that runs ``action`` once, just before it is first taken."""

    def __init__(self, lock: Any, action: Callable[[], None]) -> None:
        self._lock, self._actions = lock, [action]

    def __enter__(self) -> Any:
        if self._actions:
            self._actions.pop()()
        return self._lock.__enter__()

    def __exit__(self, *exc: object) -> None:
        self._lock.__exit__(*exc)


def test_a_transaction_that_completes_while_the_report_is_read_has_its_count(traced, monkeypatch):
    app, handle, run = traced
    recorder = handle.context.capture.transactions
    monkeypatch.setattr(recorder, "_lock", _Interleaved(recorder._lock, lambda: run(3)))
    assert _counts(app) == [3]


def test_an_open_transaction_counts_the_statements_it_ran_so_far(traced):
    sa = pytest.importorskip("sqlalchemy")
    app, _, _ = traced
    with app.state.engine.begin() as connection:
        time.sleep(0.005)  # the statements fall in a later millisecond than the start
        for _ in range(3):
            connection.execute(sa.text("select 1"))
        counts = _counts(app)
    assert counts == [3]


def test_a_transaction_that_ends_after_the_report_copied_it_has_only_its_own_statements(traced, monkeypatch):
    app, handle, _ = traced
    trace, recorder = handle.context.capture.sql_trace, handle.context.capture.transactions
    count = trace.count_for_connection
    with app.state.engine.connect() as connection:
        transaction = connection.begin()
        connection.exec_driver_sql("select 1")

        def counted(connection_id: str | None, start_total: int) -> int | None:
            monkeypatch.setattr(trace, "count_for_connection", count)
            transaction.commit()
            with connection.begin():
                connection.exec_driver_sql("select 1")
            return count(connection_id, start_total)

        monkeypatch.setattr(trace, "count_for_connection", counted)
        assert recorder.report()["entries"][0]["sqlStatementCount"] == 1
