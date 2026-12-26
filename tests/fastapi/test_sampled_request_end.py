"""What the end of a request that the sampler left out decides: the work after it, and what was rolled back in it."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.responses import StreamingResponse
from tests.fastapi.test_sampled_children import QUERY, SINKS, Fixed, World, _holder, _nothing_left

from fastapi import BackgroundTasks, FastAPI, HTTPException
from sharpit import install
from sharpit.engine.capture.correlation import REQUEST
from sharpit.engine.capture.transactions import TransactionRecorder
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.sinks.text import check_text

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy
__all__ = ["_nothing_left"]

SOURCES = ("sql", "transaction", "connection")


def _counts(world: World) -> dict[str, int]:
    return {source: len(world.events(source)) for source in SOURCES}


def _over() -> bool:
    info = REQUEST.get()
    assert info is not None
    return info.call_returned


def _late_work(world: World, statement: Any) -> list[bool]:
    """Run ``statement`` in a task that ``/later`` leaves behind, after the request ended."""
    over: list[bool] = []
    left: list[asyncio.Task[None]] = []

    async def later() -> None:
        while not _over():
            await asyncio.sleep(0.001)
        over.append(_over())
        statement()

    @world.app.get("/later")
    async def spawn() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        left.append(asyncio.create_task(later()))
        return {"ok": True}

    @world.app.get("/join")
    async def join() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        await left[0]
        return {"ok": True}

    with world.client:
        world.client.get("/later")
        world.client.get("/join")
    return over


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_a_task_records_its_work_after_the_request_ended(tmp_path: Path, answer: bool) -> None:
    world = World(tmp_path, Fixed(answer))
    assert _late_work(world, world.statement) == [True]
    assert _counts(world) == dict.fromkeys(SOURCES, 1)
    assert [event["statements"] for event in world.events("connection")] == [1]
    assert [row["sqlStatementCount"] for row in world.transactions()["entries"]] == [1]


def test_a_template_read_after_the_request_ended_is_not_a_check_that_sampling_left_out(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    """The values of a request are gone when it ended, so a sampled request has no check of it either."""
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook

    matcher = world.handle.context.capture.sink_matcher
    assert matcher is not None

    @world.app.get("/template")
    def template() -> None:  # pyright: ignore[reportUnusedFunction]
        check_text(matcher, "template", "a template that is read", REQUEST.get())

    world.client.get("/template")
    assert _holder(world)["requestsNotSampled"] == 1, "the control: the same read inside a request is one"
    assert _late_work(world, template) == [True]
    assert _holder(world)["requestsNotSampled"] == 1


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_a_thread_records_its_work_after_the_request_ended(tmp_path: Path, answer: bool) -> None:
    world = World(tmp_path, Fixed(answer))
    ended = threading.Event()
    over: list[bool] = []
    workers: list[threading.Thread] = []

    def work() -> None:
        ended.wait(30)
        over.append(_over())
        world.statement()

    @world.app.get("/thread")
    def spawn() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        workers.append(threading.Thread(target=contextvars.copy_context().run, args=(work,)))
        workers[0].start()
        return {"ok": True}

    world.client.get("/thread")
    ended.set()
    workers[0].join()
    assert over == [True]
    assert _counts(world) == dict.fromkeys(SOURCES, 1)


def test_work_that_outlives_a_left_out_request_is_recorded_when_it_ends(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    began, ended = threading.Event(), threading.Event()
    workers: list[threading.Thread] = []

    def work() -> None:
        with world.engine.connect() as conn:  # closed without a commit
            conn.execute(sa.text(QUERY), {"id": 1})
            began.set()
            ended.wait(30)

    @world.app.get("/thread")
    def spawn() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        workers.append(threading.Thread(target=contextvars.copy_context().run, args=(work,)))
        workers[0].start()
        began.wait(30)
        return {"ok": True}

    world.client.get("/thread")
    ended.set()
    workers[0].join()
    assert _counts(world) == {"sql": 0, "transaction": 1, "connection": 1}


def test_a_background_task_ends_before_its_request_and_keeps_only_its_failed_work(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    over: list[bool] = []

    def work(statement: str) -> None:
        over.append(_over())
        with contextlib.suppress(sa.exc.OperationalError), world.engine.begin() as conn:
            conn.exec_driver_sql(statement)

    @world.app.get("/background")
    def run(tasks: BackgroundTasks, statement: str) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        tasks.add_task(work, statement)
        return {"ok": True}

    world.client.get("/background", params={"statement": "SELECT 1"})
    assert _counts(world) == dict.fromkeys(SOURCES, 0)
    world.client.get("/background", params={"statement": "SELECT 1 FROM nowhere"})
    assert over == [False, False]
    assert [event["failed"] for event in world.events("sql")] == [True]
    assert len(world.events("http")) == 1


# --- a transaction that is rolled back or committed ------------------------------------------------------------------


def _recorder(world: World) -> TransactionRecorder:
    recorder = world.handle.context.capture.transactions
    assert isinstance(recorder, TransactionRecorder)
    return recorder


def test_a_read_while_an_exception_is_handled_is_routine(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/cached")
    def cached() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        try:
            {}["name"]
        except KeyError:  # a cache miss
            with world.engine.connect() as conn:
                conn.execute(sa.text(QUERY), {"id": 1})
        return {"ok": True}

    world.client.get("/cached")
    assert world.events("transaction") == []
    assert world.events("http") == []


def test_an_error_raised_while_another_is_handled_keeps_its_transaction(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/fallback")
    def fallback() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        try:
            {}["name"]
        except KeyError:
            with contextlib.suppress(ValueError), world.engine.begin() as conn:
                conn.execute(sa.text(QUERY), {"id": 1})
                raise ValueError("no") from None
        return {"ok": True}

    world.client.get("/fallback")
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]


class _Clock:
    """The clocks of the transaction recorder, moved by hand."""

    def __init__(self) -> None:
        self.ns = 1_800_000_000_000_000_000

    def time_ns(self) -> int:
        return self.ns

    perf_counter_ns = time_ns

    def pass_ms(self, ms: int) -> None:
        self.ns += ms * 1_000_000


class _Journal:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def accepts(self, source: str) -> bool:
        return source == "transaction"

    def offer(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def count_dropped(self, source: str) -> None:
        raise AssertionError(source)


def _commit(monkeypatch: pytest.MonkeyPatch, sampled: bool, error: BaseException | None) -> tuple[Any, Any]:
    """A commit sent 10 ms after the begin, whose connection is used again 150 ms later."""
    clock, journal = _Clock(), _Journal()
    monkeypatch.setattr("sharpit.engine.capture.transactions.time", clock)
    recorder = TransactionRecorder(
        Masker(Exposure.MASKED, True), application=lambda: None, slow_threshold_ms=100, journal=journal
    )
    entry = recorder.begin(
        1, parent=None, method="m", thread="t", trace_id="r", connection_id=None, request_id="r", sampled=sampled
    )
    clock.pass_ms(10)
    recorder.end(entry, "COMMITTED", settle=True)
    clock.pass_ms(150)
    recorder.settle(entry, error)
    return recorder.report(), journal.events


def test_a_connection_held_after_the_commit_is_no_slow_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    report, events = _commit(monkeypatch, sampled=False, error=None)
    assert events == []
    assert report["entries"] == []


def test_a_commit_that_failed_is_recorded_when_it_did(monkeypatch: pytest.MonkeyPatch) -> None:
    report, events = _commit(monkeypatch, sampled=False, error=ValueError("no"))
    assert [(row["status"], row["durationMillis"]) for row in report["entries"]] == [("UNKNOWN", 160)]
    assert [event["failedOrSlow"] for event in events] == [True]


ROLLBACKS = [("raises", 1), ("answers-500", 1), ("answers-404", 0), ("answers-200", 0)]


@pytest.mark.parametrize(("outcome", "kept"), ROLLBACKS)
def test_the_rollback_of_an_async_engine_is_kept_when_its_request_fails(
    tmp_path: Path, outcome: str, kept: int
) -> None:
    """The greenlet that rolls back does not see the exception of the application; the request's end does."""
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    world = World(tmp_path, Fixed(False))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")
    errors: dict[str, Exception] = {
        "raises": ValueError("no"),
        "answers-500": HTTPException(500),
        "answers-404": HTTPException(404),
    }

    @world.app.get("/async")
    async def run() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        try:
            async with engine.begin() as conn:
                await conn.execute(sa.text("SELECT 1"))
                raise errors.get(outcome, KeyError("handled"))
        except KeyError:
            return {"ok": True}
        finally:
            await engine.dispose()

    world.client.get("/async")
    assert [event["rolledBack"] for event in world.events("transaction")] == [True] * kept
    report = world.transactions()
    assert [row["status"] for row in report["entries"]] == ["ROLLED_BACK"] * kept
    assert report["totalCaptured"] == kept


def test_a_request_that_is_kept_without_a_failure_does_not_record_its_reads(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/mixed")
    def mixed() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with world.engine.connect() as conn:
            conn.execute(sa.text(QUERY), {"id": 1})
        with contextlib.suppress(sa.exc.OperationalError), world.engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1 FROM nowhere")
        return {"ok": True}

    world.client.get("/mixed")
    assert len(world.events("http")) == 1
    assert [event["failureClass"] for event in world.events("transaction")] == ["sqlalchemy.exc.OperationalError"]


def test_the_rollbacks_that_wait_for_the_end_of_their_request_are_bounded(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    requests: list[Any] = []

    @world.app.get("/many")
    def many() -> None:  # pyright: ignore[reportUnusedFunction]
        requests.append(REQUEST.get())
        for _ in range(60):
            with world.engine.connect() as conn:
                conn.execute(sa.text(QUERY), {"id": 1})
        raise HTTPException(500)

    world.client.get("/many")
    assert len(world.events("transaction")) == 16
    assert _recorder(world)._open == {}  # pyright: ignore[reportPrivateUsage]
    assert requests[0].undecided is None


# --- streaming responses, cancelled requests, nested applications ----------------------------------------------------


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_the_work_of_a_streamed_body_shares_the_decision_of_its_request(tmp_path: Path, answer: bool) -> None:
    world = World(tmp_path, Fixed(answer))

    @world.app.get("/stream")
    def stream() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def body() -> Iterator[str]:
            for _ in range(3):
                world.statement()
                yield "x"

        return StreamingResponse(body())

    assert world.client.get("/stream").text == "xxx"
    assert _counts(world) == dict.fromkeys(SOURCES, 3 if answer else 0)
    assert len(world.events("http")) == int(answer)


def test_a_streamed_body_that_fails_keeps_its_request_and_transaction(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/stream")
    def stream() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        def body() -> Iterator[str]:
            yield "x"
            with world.engine.begin() as conn:
                conn.execute(sa.text(QUERY), {"id": 1})
                raise ValueError("no")

        return StreamingResponse(body())

    world.client.get("/stream")
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]
    assert [event["childrenSampled"] for event in world.events("http")] == [False]


def test_a_streamed_body_of_an_async_engine_that_fails_keeps_its_transaction(tmp_path: Path) -> None:
    """The status was sent before the failure, so only the exception that escapes tells that the request failed."""
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    world = World(tmp_path, Fixed(False))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")

    @world.app.get("/stream")
    async def stream() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        async def body() -> AsyncIterator[str]:
            yield "x"
            try:
                async with engine.begin() as conn:
                    await conn.execute(sa.text("SELECT 1"))
                    raise ValueError("no")
            finally:
                await engine.dispose()

        return StreamingResponse(body())

    world.client.get("/stream")
    assert [event["status"] for event in world.events("http")] == [200]
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]


def test_a_client_that_leaves_a_stream_of_an_async_engine_keeps_the_rollback(tmp_path: Path) -> None:
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    world = World(tmp_path, Fixed(False))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")

    async def stream(_scope: Any, receive: Any, send: Any) -> None:
        # it reads the disconnect itself: a cancelled aiosqlite connection can block the end of the event loop
        async with engine.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
            await receive()

    world.app.mount("/stream", stream)

    async def main() -> None:
        async def receive() -> dict[str, str]:
            return {"type": "http.disconnect"}

        async def send(_message: Any) -> None:
            return None

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET",
            "scheme": "http", "path": "/stream/", "raw_path": b"/stream/", "root_path": "", "query_string": b"",
            "headers": [], "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 80),
        }  # fmt: skip
        await asyncio.wait_for(world.app(scope, receive, send), 30)
        await engine.dispose()

    asyncio.run(main())
    assert len(world.events("http")) == 1
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]


def test_an_event_stream_that_is_left_out_keeps_its_request_and_not_its_work(tmp_path: Path) -> None:
    """Its request is never routine: how long it was open says nothing of its speed."""
    world = World(tmp_path, Fixed(False))

    @world.app.get("/feed")
    async def feed() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
        async def body() -> AsyncIterator[str]:
            world.statement()
            yield "data: x\n\n"

        return StreamingResponse(body(), media_type="text/event-stream")

    world.client.get("/feed")
    assert _counts(world) == dict.fromkeys(SOURCES, 0)
    assert [event["childrenSampled"] for event in world.events("http")] == [False]


async def _cancelled(app: Any, path: str, entered: asyncio.Event) -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        del message

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 50000), "server": ("localhost", 80),
    }  # fmt: skip
    task = asyncio.create_task(app(scope, receive, send))
    await entered.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("engine_kind", ["sync", "async"])
def test_a_cancelled_request_keeps_the_transaction_it_rolled_back(tmp_path: Path, engine_kind: str) -> None:
    world = World(tmp_path, Fixed(False))
    entered: list[asyncio.Event] = []
    if engine_kind == "async":
        pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    @world.app.get("/waits-sync")
    async def waits_sync() -> None:  # pyright: ignore[reportUnusedFunction]
        with world.engine.begin() as conn:
            conn.execute(sa.text(QUERY), {"id": 1})
            entered[0].set()
            await asyncio.sleep(60)

    @world.app.get("/waits-async")
    async def waits_async() -> None:  # pyright: ignore[reportUnusedFunction]
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")
        try:
            async with engine.begin() as conn:
                await conn.execute(sa.text("SELECT 1"))
                entered[0].set()
                await asyncio.sleep(60)
        finally:
            await engine.dispose()

    async def main() -> None:
        entered.append(asyncio.Event())
        await _cancelled(world.app, f"/waits-{engine_kind}", entered[0])

    asyncio.run(main())
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]
    assert [event["childrenSampled"] for event in world.events("http")] == [False]


def test_an_application_mounted_in_another_shares_its_decision(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    inner = FastAPI()

    @inner.get("/owners")
    def owners() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        world.statement()
        return {"ok": True}

    world.app.mount("/inner", inner)
    assert world.client.get("/inner/owners").status_code == 200
    assert _counts(world) == dict.fromkeys(SOURCES, 0)


@pytest.mark.parametrize(("outer", "inner"), [(True, False), (False, True)], ids=["inner-left-out", "outer-left-out"])
def test_two_nested_installs_decide_each_for_its_own_journal(tmp_path: Path, outer: bool, inner: bool) -> None:
    world = World(tmp_path, Fixed(outer))
    app = FastAPI()

    @app.get("/owners")
    def owners() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        world.statement()
        return {"ok": True}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[world.engine],
        state_dir=str(tmp_path / "inner-state"),
    )
    journal = handle.context.capture.journal
    assert journal is not None
    journal.sampler = Fixed(inner)
    world.app.mount("/inner", app)
    try:
        assert world.client.get("/inner/owners").status_code == 200
        world.client.get("/owners/1")
        # the inner request is the current one while its handler runs: its work is the inner journal's alone
        assert {source: len(journal.records(source)) for source in SOURCES} == dict.fromkeys(SOURCES, int(inner))
        assert _counts(world) == dict.fromkeys(SOURCES, int(outer))
        assert (len(world.events("http")), len(journal.records("http"))) == (2 * outer, int(inner))
    finally:
        handle.uninstall_capture()
