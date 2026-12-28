"""Where a statement ran (``onEventLoop`` of the ``sql`` journal event), and the check that reads it, in a real app."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.concurrency import run_in_threadpool

from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response, WebSocket
from sharpit import install
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.sources import dispatch, sqlite
from sharpit.engine.sqltext import Dialect

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy

KIND = "event-loop-blocking"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Any]:
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'loop.db'}")
    yield eng
    eng.dispose()


@contextlib.contextmanager
def _client(app: FastAPI, *engines: Any) -> Iterator[tuple[TestClient, Any]]:
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=list(engines))
    try:
        with TestClient(app) as client:
            yield client, handle.context
    finally:
        handle.uninstall_capture()
        sqlite.detach_all()


def _query(engine: Any) -> int:
    with engine.connect() as conn:
        return conn.scalar(sa.text("select 1"))


def _on_loop(ctx: Any) -> list[object]:
    return [event.get("onEventLoop", "absent") for event in ctx.capture.journal.records("sql")]


def _found(ctx: Any) -> list[Any]:
    report: Any = insights_service(ctx).report()
    return [row for row in report["observations"] if row["kind"] == KIND]


def _check(ctx: Any) -> Any:
    report: Any = insights_service(ctx).report()
    return next(check for check in report["checks"] if check["kind"] == KIND)


def _delivered_on_the_loop(engine: Any, dialect: object) -> list[object]:
    """What the event says of a statement of ``dialect`` that an ``async def`` endpoint runs."""
    app = FastAPI()
    contexts: list[Any] = []
    event = dispatch.SqlEvent(
        "sqlalchemy", "select 1", None, False, None, 0, 7, 1, None, None, SimpleNamespace(dialect=dialect),
        Dialect.UNSUPPORTED,
    )  # fmt: skip

    @app.get("/x")
    async def handler() -> None:
        dispatch.deliver(event, contexts)

    with _client(app, engine) as (client, ctx):
        contexts.append(ctx)
        assert client.get("/x").status_code == 200
        return _on_loop(ctx)


async def _async_def(engine: Any) -> int:
    return _query(engine)


async def _threadpool(engine: Any) -> int:
    return await run_in_threadpool(_query, engine)


async def _to_thread(engine: Any) -> int:
    return await asyncio.to_thread(_query, engine)


def _private_loop(engine: Any) -> int:
    return asyncio.run(_async_def(engine))


@pytest.mark.parametrize(
    ("work", "expected"),
    [(_async_def, True), (_query, False), (_threadpool, False), (_to_thread, False), (_private_loop, None)],
    ids=["async-def", "def", "run_in_threadpool", "to_thread", "asyncio.run-in-a-worker-thread"],
)
def test_a_statement_says_whether_it_ran_on_the_loop_that_serves_the_app(
    engine: Any, work: Callable[[Any], Any], expected: bool | None
) -> None:
    app = FastAPI()

    if inspect.iscoroutinefunction(work):

        @app.get("/x")
        async def on_the_loop() -> int:
            return await work(engine)

    else:

        @app.get("/x")
        def in_a_thread() -> int:
            return work(engine)

    with _client(app, engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [expected] * 3
        assert [row["affected"] for row in _found(ctx)] == ([3] if expected else [])


def test_an_async_engine_never_holds_the_loop(tmp_path: Path) -> None:
    pytest.importorskip("aiosqlite")
    asyncio_ext = pytest.importorskip("sqlalchemy.ext.asyncio")
    async_engine = asyncio_ext.create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")
    app = FastAPI()

    @app.get("/x")
    async def handler() -> int:
        async with async_engine.connect() as conn:
            return await conn.scalar(sa.text("select 1"))

    with _client(app, async_engine.sync_engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [False] * 3
        assert _found(ctx) == []
        assert _check(ctx)["eligibleRequests"] == 3


def _mapped(engine: Any) -> Any:
    """A mapped class whose table exists in the database of ``engine``."""
    orm = pytest.importorskip("sqlalchemy.orm")
    base = orm.declarative_base()
    note = type("Note", (base,), {"__tablename__": "note", "id": sa.Column(sa.Integer, primary_key=True)})
    base.metadata.create_all(engine)
    return note


def test_a_synchronous_orm_session_holds_the_loop(engine: Any) -> None:
    note = _mapped(engine)
    app = FastAPI()

    @app.get("/x")
    async def handler() -> int:
        with sa.orm.Session(engine) as session:
            return len(session.scalars(sa.select(note)).all())

    with _client(app, engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [True] * 3
        assert [(row["subject"], row["affected"]) for row in _found(ctx)] == [("GET /x", 3)]


def test_a_lazy_load_in_an_async_endpoint_holds_the_loop(engine: Any) -> None:
    orm = pytest.importorskip("sqlalchemy.orm")
    base = orm.declarative_base()

    class Author(base):
        __tablename__ = "author"
        id = sa.Column(sa.Integer, primary_key=True)
        books = orm.relationship("Book")

    class Book(base):
        __tablename__ = "book"
        id = sa.Column(sa.Integer, primary_key=True)
        author_id = sa.Column(sa.ForeignKey("author.id"))

    base.metadata.create_all(engine)
    with orm.Session(engine) as session:
        session.add(Author(id=1, books=[Book(id=1)]))
        session.commit()
    app = FastAPI()

    def load() -> Any:
        with orm.Session(engine, expire_on_commit=False) as session:
            return session, session.get(Author, 1)

    @app.get("/x")
    async def handler() -> int:
        session, author = await run_in_threadpool(load)
        with session:
            session.add(author)
            return len(author.books)

    with _client(app, engine) as (client, ctx):
        assert client.get("/x").json() == 1
        assert _on_loop(ctx) == [False, True]
        assert [row["affected"] for row in _found(ctx)] == [1]


def test_an_async_orm_session_never_holds_the_loop(engine: Any, tmp_path: Path) -> None:
    pytest.importorskip("aiosqlite")
    asyncio_ext = pytest.importorskip("sqlalchemy.ext.asyncio")
    note = _mapped(engine)
    async_engine = asyncio_ext.create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop.db'}")
    app = FastAPI()

    @app.get("/x")
    async def handler() -> int:
        async with asyncio_ext.AsyncSession(async_engine) as session:
            return len((await session.scalars(sa.select(note))).all())

    with _client(app, async_engine.sync_engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [False] * 3
        assert _found(ctx) == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql+asyncpg://", False),
        ("postgresql+psycopg_async://", False),
        ("sqlite+aiosqlite://", False),
        ("mysql+aiomysql://", False),
        ("mysql+asyncmy://", False),
        ("oracle+oracledb_async://", False),
        ("postgresql+psycopg://", True),
        ("mysql+pymysql://", True),
        ("oracle+oracledb://", True),
    ],
)
def test_the_dialect_says_whether_a_driver_waits_on_the_loop(engine: Any, url: str, expected: bool) -> None:
    """The dialect classes SQLAlchemy itself resolves; no driver is imported and nothing connects."""
    assert _delivered_on_the_loop(engine, sa.engine.make_url(url).get_dialect()) == [expected]


def test_an_async_engine_of_a_driver_that_has_both_forms_never_holds_the_loop(engine: Any) -> None:
    """``postgresql+psycopg`` names a synchronous and an asynchronous dialect: ``create_async_engine`` takes the second.
    Nothing connects."""
    pytest.importorskip("psycopg")
    asyncio_ext = pytest.importorskip("sqlalchemy.ext.asyncio")
    async_engine = asyncio_ext.create_async_engine("postgresql+psycopg://")
    assert _delivered_on_the_loop(engine, async_engine.sync_engine.dialect) == [False]


@pytest.mark.parametrize(
    "dialect", [SimpleNamespace(), SimpleNamespace(is_async="yes"), None], ids=["no-flag", "no-boolean", "no-dialect"]
)
def test_a_dialect_that_does_not_say_whether_it_is_async_leaves_it_unknown(engine: Any, dialect: object) -> None:
    assert _delivered_on_the_loop(engine, dialect) == [None]


@pytest.mark.parametrize("closed", [True, False], ids=["closed", "stopped"])
def test_a_loop_left_from_an_earlier_server_leaves_it_unknown(engine: Any, closed: bool) -> None:
    """An application served by asyncio and then by another async library (trio) keeps the loop that has ended."""
    ended = asyncio.new_event_loop()
    ended.run_until_complete(asyncio.sleep(0))
    if closed:
        ended.close()
    app = FastAPI()
    with _client(app, engine) as (_, ctx):
        ctx.capture.loop = ended
        _query(engine)
        assert _on_loop(ctx) == [None]
    ended.close()


def test_no_loop_known_to_serve_the_app_leaves_it_unknown(engine: Any) -> None:
    """A host served by another async library (trio) has no asyncio loop: its thread looks like a worker's."""
    app = FastAPI()
    with _client(app, engine) as (_, ctx):
        ctx.capture.loop = None
        _query(engine)
        assert _on_loop(ctx) == [None]


def test_a_sqlite3_connection_of_the_standard_library_holds_the_loop_too(tmp_path: Path) -> None:
    import sqlite3  # noqa: PLC0415

    app = FastAPI()

    @app.get("/x")
    async def handler() -> int:
        with contextlib.closing(sqlite3.connect(tmp_path / "raw.db")) as conn:
            return conn.execute("select 1").fetchone()[0]

    with _client(app) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [True] * 3
        assert len(_found(ctx)) == 1


def test_start_up_and_shutdown_on_the_loop_are_no_finding(engine: Any) -> None:
    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        for _attempt in range(3):
            _query(engine)
        yield
        for _attempt in range(3):
            _query(engine)

    app = FastAPI(lifespan=lifespan)

    @app.get("/x")
    def handler() -> None: ...

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    ctx = handle.context
    try:
        with TestClient(app) as client:
            for _ in range(3):
                assert client.get("/x").status_code == 200
        # which loop serves the app is not known yet while the app starts
        assert _on_loop(ctx) == [None, None, None, True, True, True]
        assert _found(ctx) == []
        assert _check(ctx)["eligibleRequests"] == 0
    finally:
        handle.uninstall_capture()


def test_a_statement_that_runs_once_at_the_first_request_is_a_finding_that_does_not_recur(engine: Any) -> None:
    app = FastAPI()
    prepared: list[int] = []

    @app.get("/x")
    async def handler() -> None:
        if not prepared:
            prepared.append(_query(engine))

    with _client(app, engine) as (client, ctx):
        for _ in range(5):
            assert client.get("/x").status_code == 200
        rows = _found(ctx)
        assert [(row["status"], row["listed"], row["affected"]) for row in rows] == [("OBSERVED", True, 1)]
        assert "it recurs" not in rows[0]["sentence"]


def test_an_async_background_task_and_an_async_dependency_hold_the_loop_like_the_endpoint(engine: Any) -> None:
    app = FastAPI()

    async def later() -> None:
        _query(engine)

    async def dependency() -> int:
        return _query(engine)

    @app.get("/background")
    async def background(tasks: BackgroundTasks) -> None:
        tasks.add_task(later)

    @app.get("/dependency")
    def dependent(_: int = Depends(dependency)) -> None: ...

    with _client(app, engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/background").status_code == 200
            assert client.get("/dependency").status_code == 200
        assert _on_loop(ctx) == [True] * 6
        assert sorted(row["subject"] for row in _found(ctx)) == ["GET /background", "GET /dependency"]


def test_an_async_middleware_holds_the_loop_for_the_request_it_serves(engine: Any) -> None:
    app = FastAPI()

    @app.middleware("http")
    async def authorise(request: Request, call_next: Callable[[Request], Any]) -> Response:
        _query(engine)
        return await call_next(request)

    @app.get("/x")
    def handler() -> None: ...

    with _client(app, engine) as (client, ctx):
        assert client.get("/x").status_code == 200
        assert _on_loop(ctx) == [True]
        assert [(row["subject"], row["affected"]) for row in _found(ctx)] == [("GET /x", 1)]


def test_a_statement_of_a_websocket_handler_is_not_counted(engine: Any) -> None:
    app = FastAPI()

    @app.get("/x")
    def handler() -> None: ...

    @app.websocket("/ws")
    async def socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json(_query(engine))
        await websocket.close()

    with _client(app, engine) as (client, ctx):
        assert client.get("/x").status_code == 200
        with client.websocket_connect("/ws") as connection:
            assert connection.receive_json() == 1
        assert _on_loop(ctx) == [True]
        assert _found(ctx) == []
        assert _check(ctx)["eligibleRequests"] == 0


def test_the_finding_names_the_line_that_ran_the_statement(engine: Any) -> None:
    app = FastAPI()

    @app.get("/x")
    async def handler() -> int:
        return _query(engine)

    with _client(app, engine) as (client, ctx):
        for _ in range(3):
            assert client.get("/x").status_code == 200
        assert [f"`{__name__}:_query:" in row["sentence"] for row in _found(ctx)] == [True]


def _call_out() -> int:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        return client.get("https://stock.example.test/items").status_code


async def _call_out_on_the_loop() -> int:
    return _call_out()


async def _call_out_awaited() -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        return (await client.get("https://stock.example.test/items")).status_code


@pytest.mark.parametrize(
    ("endpoint", "eligible", "found"),
    [(_call_out_on_the_loop, 1, 1), (_call_out, 1, 0), (_call_out_awaited, 0, 0)],
    ids=["httpx.Client in async def", "httpx.Client in def", "httpx.AsyncClient"],
)
def test_a_synchronous_http_call_is_reported_only_when_it_held_the_loop(
    endpoint: Callable[[], Any], eligible: int, found: int
) -> None:
    app = FastAPI()
    app.get("/call")(endpoint)
    with _client(app) as (client, ctx):
        assert client.get("/call").json() == 200
        assert _check(ctx)["eligibleRequests"] == eligible
        sentences = [row["sentence"] for row in _found(ctx)]
        details: list[Any] = [insights_service(ctx).insight(row["id"]) for row in _found(ctx)]
        threads = {event["thread"] for event in ctx.capture.journal.records("rest-client")}
    assert len(sentences) == found
    assert all(row["cells"][1] in threads - {""} for detail in details for row in detail["rows"])
    assert all(row["cells"][2] == "GET stock.example.test/items" for detail in details for row in detail["rows"])
    assert all("`GET /call` started 1 httpx.Client call on an event-loop thread" in s for s in sentences)
