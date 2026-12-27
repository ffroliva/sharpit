"""The ``orm`` journal event: one per ORM session and request (BootUI ``OrmPayload``, ``OrmSessionEvents``)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
import weakref
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import orm  # noqa: E402

from fastapi import Depends, FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo, internal  # noqa: E402
from sharpit.engine.capture.orm_journal import FlushKind, FlushWindow, SessionMeter  # noqa: E402
from sharpit.engine.capture.request_journal.timeline import orm_flushes  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.sqla import session_events  # noqa: E402
from sharpit.fastapi.capture import HOOK_SQLA_LISTENERS  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

FIELDS = {
    "source", "epochMillis", "durationNanos", "traceId", "thread", "requestId", "failedOrSlow", "persistenceUnit",
    "statements", "statementNanos", "connectionAcquisitions", "acquisitionNanos", "flushes", "commitFlushes",
    "flushNanos", "partialFlushes", "partialFlushNanos", "dirtyEntities", "entitiesInContext", "entitiesLowerBound",
    "wrote", "flushTimeline",
}  # fmt: skip


class Base(orm.DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "item"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String, unique=True)


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _install(sources: tuple[str, ...] = ("orm",), **options: Any) -> Any:
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    app = FastAPI()
    handle: Any = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=sources,
        **options,
    )
    handle.engine, handle.host = engine, app
    return handle


def _records(handle: Any) -> tuple[dict[str, Any], ...]:
    return handle.context.capture.journal.records("orm")


def _only(handle: Any) -> dict[str, Any]:
    records = _records(handle)
    assert len(records) == 1
    return records[0]


def _info(handle: Any, request_id: str = "r1", **fields: Any) -> RequestInfo:
    return RequestInfo(request_id, handle.context.context_id, "GET", "/x", None, 0, None, **fields)


@contextmanager
def _inside(info: RequestInfo) -> Generator[None]:
    token = REQUEST.set(info)
    try:
        yield
    finally:
        REQUEST.reset(token)


def _end(handle: Any, info: RequestInfo) -> None:
    info.call_returned = True  # as the capture middleware ends a request
    sqla.request_ended(handle.context, info)


@contextmanager
def _request(handle: Any, request_id: str = "r1", **fields: Any) -> Generator[RequestInfo]:
    info = _info(handle, request_id, **fields)
    with _inside(info):
        yield info
    _end(handle, info)


# ported: OrmObservationsTests.aSessionMeterCountsOnlyAutoFlushesThatWroteAndReportsFlushTimeWithoutItsStatements
def test_a_session_meter_counts_only_auto_flushes_that_wrote_and_reports_flush_time_without_its_statements():
    started = time.perf_counter_ns()
    meter = SessionMeter("r-meter")
    # an auto-flush that executes nothing
    meter.flush_ended(FlushWindow(meter, FlushKind.AUTO), time.perf_counter_ns(), 0)
    meter.statement(0, False)
    # one that writes a pending insert before the next query
    window = FlushWindow(meter, FlushKind.AUTO)
    before = time.perf_counter_ns()
    time.sleep(0.02)
    meter.statement(time.perf_counter_ns() - before, True)
    meter.flush_ended(window, time.perf_counter_ns(), 4)
    elapsed = time.perf_counter_ns() - started
    meter.flush_ended(FlushWindow(meter, FlushKind.COMMIT), time.perf_counter_ns(), 4)
    event: Any = meter.event()
    assert set(event) == FIELDS
    assert event["requestId"] == "r-meter"
    assert event["statements"] == 2
    assert event["partialFlushes"] == 1  # only the auto-flush that wrote
    assert event["flushes"] == 1
    assert event["entitiesInContext"] == 4
    assert event["partialFlushNanos"] + event["statementNanos"] <= elapsed
    assert [(flush["auto"], flush["entities"]) for flush in event["flushTimeline"]] == [(True, 4), (False, 4)]


# ported: OrmObservationsTests.aSessionThatNeverFlushedReportsNoContextSizeAndOneThatDidNothingIsNotPublished
def test_a_session_that_never_flushed_reports_no_context_size_and_one_that_did_nothing_is_not_published():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as idle, orm.Session(handle.engine) as read_only:
        idle.connection()  # a connection, and nothing done with it
        read_only.execute(sa.select(Item)).all()
    assert _only(handle)["entitiesInContext"] is None


def test_orm_journal_event_offered_once_per_session_and_request_with_bootui_fields():
    handle = _install()
    with _request(handle, "0123456789abcdef"), orm.Session(handle.engine) as session:
        item = Item(name="a")
        session.add(item)
        session.commit()
        session.refresh(item)  # a second transaction of the same session
        item.name = "b"
        session.commit()
        assert _records(handle) == ()  # published when the request ends
    event = _only(handle)
    assert set(event) == FIELDS
    assert event["requestId"] == "0123456789abcdef"
    assert event["thread"] == "MainThread"
    assert event["statements"] == 3
    assert event["statementNanos"] > 0
    assert event["connectionAcquisitions"] == 2
    assert event["acquisitionNanos"] is None
    assert event["flushes"] == 2
    assert event["flushNanos"] > 0
    assert event["dirtyEntities"] == 1
    assert event["entitiesInContext"] == 1
    assert event["wrote"] is True


def test_the_request_end_publishes_a_session_whose_dependency_commits_after_the_response():
    handle = _install(("orm", "http"))

    def database() -> Iterator[Any]:
        with orm.Session(handle.engine) as session:
            yield session
            session.add(Item(name="late"))
            session.commit()

    @handle.host.get("/items")
    def items(session: Any = Depends(database)) -> int:  # noqa: B008 - how FastAPI declares a dependency
        session.add(Item(name="a"))
        session.commit()
        return len(session.scalars(sa.select(Item)).all())

    with TestClient(handle.host, client=("127.0.0.1", 50000)) as client:
        assert client.get("/items").json() == 1
    (http,) = handle.context.capture.journal.records("http")
    event = _only(handle)
    assert event["requestId"] == http["requestId"]
    assert event["connectionAcquisitions"] == 2
    assert event["commitFlushes"] == 2


def test_a_flush_that_raises_closes_its_measurement_and_the_next_one_starts_afresh():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        session.commit()
        session.add(Item(name="a"))
        with pytest.raises(sa.exc.IntegrityError):
            session.flush()
        state = session.info[session_events.INFO_KEY]
        assert state.flush is None
        session.rollback()
        time.sleep(0.05)
        session.add(Item(name="b"))
        session.flush()
    event = _only(handle)
    assert event["flushes"] == 3
    assert event["flushTimeline"][2]["durationNanos"] < 50_000_000


def test_a_flush_that_finds_nothing_to_do_is_dropped_and_the_commit_after_it_is_not_its_end():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))

        def expunge(target: Any, context: Any, instances: Any) -> None:
            target.expunge_all()

        sa.event.listen(session, "before_flush", expunge)
        session.add(Item(name="a"))
        session.flush()
        session.commit()
    assert _only(handle)["flushes"] == 0


def test_auto_explicit_and_commit_flushes_are_told_apart():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="auto"))
        session.execute(sa.select(Item)).all()
        session.add(Item(name="explicit"))
        session.flush()
        session.add(Item(name="commit"))
        session.commit()
    event = _only(handle)
    assert event["partialFlushes"] == 1
    assert event["flushes"] == 2
    assert event["commitFlushes"] == 1
    assert [flush["auto"] for flush in event["flushTimeline"]] == [True, False, False]


def test_a_function_of_the_application_named_like_sqlalchemys_is_an_explicit_flush():
    handle = _install()

    def _autoflush(session: Any) -> None:
        session.flush()

    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        _autoflush(session)
    event = _only(handle)
    assert event["partialFlushes"] == 0
    assert event["flushes"] == 1


def test_the_stack_is_read_once_per_flush_and_never_past_fourteen_frames(monkeypatch: pytest.MonkeyPatch):
    handle = _install()
    walks = 0
    real = session_events._flush_kind

    def counted(frame: Any) -> FlushKind:
        nonlocal walks
        walks += 1
        return real(frame)

    monkeypatch.setattr(session_events, "_flush_kind", counted)
    with _request(handle), orm.Session(handle.engine) as session:
        session.add_all([Item(name="a"), Item(name="b")])
        session.flush()
        for _ in range(5):
            session.execute(sa.text("select 1"))
    assert _only(handle)["statements"] > 5
    assert walks == 1

    class Frame:
        """An endless stack that never reaches ``Session.flush``."""

        reads = 0
        f_code = type("Code", (), {"co_name": "other"})
        f_globals: dict[str, object] = {}

        @property
        def f_back(self) -> Frame:
            Frame.reads += 1
            return self

    assert real(Frame()) is FlushKind.EXPLICIT  # type: ignore[arg-type]
    assert Frame.reads == session_events.MAX_FRAMES


class OwnSession(orm.Session):
    def flush(self, objects: Any = None) -> None:
        super().flush()


@pytest.mark.parametrize("make", ["subclass", "sessionmaker", "scoped", "early"])
def test_one_class_listener_covers_every_way_to_make_a_session(make: str):
    early = orm.Session()  # made before the listeners are there
    handle = _install()
    maker = orm.sessionmaker(handle.engine, class_=OwnSession)
    if make == "early":
        early.bind = handle.engine
        session: Any = early
    else:
        session = {
            "subclass": lambda: OwnSession(handle.engine),
            "sessionmaker": maker,
            "scoped": lambda: orm.scoped_session(maker),
        }[make]()
    with _request(handle):
        session.add(Item(name="a"))
        session.commit()
        session.close()
    event = _only(handle)
    assert event["commitFlushes"] == 1
    assert event["statements"] == 1


def test_a_sqlmodel_session_is_covered():
    sqlmodel = pytest.importorskip("sqlmodel")
    handle = _install()
    with _request(handle), sqlmodel.Session(handle.engine) as session:
        session.add(Item(name="a"))
        session.commit()
    assert _only(handle)["commitFlushes"] == 1


@pytest.mark.parametrize("maker", ["AsyncSession", "async_sessionmaker"])
def test_an_async_session_is_covered_and_concurrent_requests_do_not_mix(maker: str):
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext import asyncio as sa_asyncio  # noqa: PLC0415

    handle = _install()

    async def work(engine: Any, request_id: str, adds: int) -> None:
        with _request(handle, request_id):
            made = getattr(sa_asyncio, maker)
            async with made(engine) if maker == "AsyncSession" else made(engine)() as session:
                for n in range(adds):
                    session.add(Item(name=f"{request_id}-{n}"))
                    await session.flush()
                    await asyncio.sleep(0)
                await session.execute(sa.select(Item))
                await session.commit()

    async def main() -> None:
        engines = [sa_asyncio.create_async_engine("sqlite+aiosqlite://") for _ in range(2)]
        for engine in engines:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        await asyncio.gather(work(engines[0], "a", 1), work(engines[1], "b", 3))
        for engine in engines:
            await engine.dispose()

    asyncio.run(main())
    events = {event["requestId"]: event for event in _records(handle)}
    assert set(events) == {"a", "b"}
    assert (events["a"]["flushes"], events["a"]["statements"]) == (1, 2)
    assert (events["b"]["flushes"], events["b"]["statements"]) == (3, 4)


def test_two_sessions_in_one_request_have_an_event_each():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as first, orm.Session(handle.engine) as second:
        first.execute(sa.text("select 1"))
        second.execute(sa.text("select 1"))
        second.execute(sa.text("select 2"))
    assert sorted(event["statements"] for event in _records(handle)) == [1, 2]


def test_a_session_shared_by_two_requests_is_split_between_them():
    handle = _install()
    shared = orm.Session(handle.engine)
    one, two = _info(handle, "one"), _info(handle, "two")
    with _inside(one):
        shared.execute(sa.text("select 1"))
    with _inside(two):
        shared.execute(sa.text("select 1"))
        shared.execute(sa.text("select 2"))
    with _inside(one):
        shared.execute(sa.text("select 2"))
        shared.execute(sa.text("select 3"))
    _end(handle, one)
    _end(handle, two)
    assert {event["requestId"]: event["statements"] for event in _records(handle)} == {"one": 3, "two": 2}
    shared.close()


def test_a_session_that_is_never_closed_is_published_and_kept_by_nothing():
    handle = _install()
    with _request(handle) as info:
        session = orm.Session(handle.engine)
        session.execute(sa.text("select 1"))
        alive, connection = weakref.ref(session), session.connection()
    assert _only(handle)["statements"] == 1
    assert info.orm_sessions == {}
    session.close()
    assert not hasattr(connection, session_events.OWNER)
    del session
    assert alive() is None


def test_work_outside_a_request_is_published_when_its_transaction_ends():
    handle = _install()
    session = orm.Session(handle.engine)
    session.add(Item(name="a"))
    session.commit()
    assert _only(handle)["requestId"] is None
    session.execute(sa.select(Item)).all()
    session.close()
    assert [event["wrote"] for event in _records(handle)] == [True, False]


def test_work_a_request_left_behind_is_not_mixed_with_later_work():
    handle = _install()
    session = orm.Session(handle.engine)
    with _inside(_info(handle, "gone", call_returned=True)):
        session.execute(sa.text("select 1"))
    session.execute(sa.text("select 1"))
    session.execute(sa.text("select 2"))
    session.close()
    assert [(event["requestId"], event["statements"]) for event in _records(handle)] == [("gone", 1), (None, 2)]


def test_core_statements_on_the_applications_connection_after_the_session_are_not_the_sessions():
    handle = _install()
    with _request(handle), handle.engine.connect() as connection:
        with orm.Session(connection) as session:
            session.execute(sa.text("select 1"))
        connection.execute(sa.text("select 2"))
    event = _only(handle)
    assert event["statements"] == 1
    assert event["connectionAcquisitions"] == 0  # the session was given its connection


def test_a_savepoint_acquires_no_connection():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:
        with session.begin_nested():
            session.add(Item(name="a"))
        session.commit()
    event = _only(handle)
    assert event["connectionAcquisitions"] == 1
    assert event["commitFlushes"] == 1


def test_the_context_size_is_the_largest_sample_at_a_flush_or_a_commit_and_a_lower_bound():
    handle = _install()
    with orm.Session(handle.engine) as session:
        session.add_all([Item(name=str(n)) for n in range(4)])
        session.commit()
    with _request(handle), orm.Session(handle.engine) as session:
        held = session.scalars(sa.select(Item)).all()
        session.commit()  # no flush: the commit alone reads the size
        del held[1:]
        session.commit()
    event = _records(handle)[-1]
    assert event["flushes"] == 0
    assert event["entitiesInContext"] == 4
    assert event["entitiesLowerBound"] is True


def test_the_request_profile_says_at_least_for_a_lower_bound():
    flush = {"offsetNanos": 0, "durationNanos": 1, "auto": False, "entities": 4}
    (item,) = orm_flushes({"flushTimeline": [flush], "entitiesLowerBound": True}, 0)
    assert item["detail"] == "at least 4 entities in context"


@pytest.mark.parametrize(
    ("statement", "wrote"),
    [
        (sa.select(Item), False),
        (sa.insert(Item).values(name="x"), True),
        (sa.update(Item).values(name="x"), True),
        (sa.delete(Item), True),
        (sa.text("select 1"), None),
        (sa.select(sa.insert(Item).values(name="x").returning(Item.id).cte()), None),
    ],
    ids=["select", "insert", "update", "delete", "text", "cte"],
)
def test_wrote_is_unknown_for_text_and_for_a_cte(statement: Any, wrote: bool | None):
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:
        try:
            session.execute(statement)
        except sa.exc.OperationalError:  # SQLite reads no INSERT in a CTE: the statement was sent all the same
            session.rollback()
    assert _only(handle)["wrote"] is wrote


def test_a_request_that_is_not_sampled_is_not_metered_and_a_sampled_one_is():
    handle = _install()
    for request_id, sampled in (("left-out", False), ("sampled", True)):
        with _request(handle, request_id, sampled=sampled), orm.Session(handle.engine) as session:
            session.execute(sa.text("select 1"))
    assert _only(handle)["requestId"] == "sampled"


def test_sharpits_own_work_is_not_metered():
    handle = _install()
    with _request(handle), internal(), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        session.commit()
    assert _records(handle) == ()


def test_statements_are_counted_while_the_sql_trace_panel_is_paused():
    handle = _install()
    handle.context.capture.sql_trace.set_recording(False)
    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        session.commit()
    assert _only(handle)["statements"] == 1


def test_a_session_whose_events_were_missed_for_a_time_is_not_published():
    handle = _install()
    wiring = handle.context.capture.wiring
    with _request(handle), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
        wiring.suspend_hook(HOOK_SQLA_LISTENERS)
        session.execute(sa.text("select 2"))
        wiring.resume_hook(HOOK_SQLA_LISTENERS)
    assert _records(handle) == ()
    with _request(handle, "later"), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
    assert _only(handle)["requestId"] == "later"


def test_a_suspended_capture_takes_nothing_while_another_install_keeps_the_listeners():
    ours, theirs = _install(), _install()
    with _request(ours), orm.Session(ours.engine) as session:
        session.execute(sa.text("select 1"))
        ours.context.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    assert sqla.following_sessions(theirs.context) is True
    assert _records(ours) == ()


def test_two_installs_each_journal_their_own_sessions_outside_a_request():
    ours, theirs = _install(), _install()
    with orm.Session(ours.engine) as session:
        session.execute(sa.text("select 1"))
    assert len(_records(ours)) == 1
    assert _records(theirs) == ()


def test_the_listeners_are_there_only_for_a_journal_that_records_the_source_and_go_with_the_install():
    handle = _install(("sql",))
    assert sqla.following_sessions(handle.context) is False
    assert not any(sa.event.contains(orm.Session, n, fn) for n, fn in session_events._LISTENERS.items())
    handle = _install()
    assert sqla.following_sessions(handle.context) is True
    handle.uninstall_capture()
    assert not any(sa.event.contains(orm.Session, n, fn) for n, fn in session_events._LISTENERS.items())


def test_a_failing_listener_never_changes_the_applications_session(monkeypatch: pytest.MonkeyPatch):
    handle = _install()

    def broken(*_: object) -> None:
        raise RuntimeError("broken")

    session = orm.Session(handle.engine)
    session.execute(sa.text("select 1"))
    monkeypatch.setattr(session_events, "_meter", broken)
    monkeypatch.setattr(session_events, "_publish_outside", broken)
    session.add(Item(name="a"))
    session.commit()
    assert session.scalar(sa.select(sa.func.count()).select_from(Item)) == 1
    session.close()


def test_without_the_orm_nothing_of_it_is_imported_and_the_source_is_not_armed(tmp_path: Path):
    code = (
        "import sys, sqlalchemy as sa\n"
        "from fastapi import FastAPI\n"
        "from sharpit import install\n"
        "from sharpit.engine import sqla\n"
        "for name in [m for m in sys.modules if m.startswith('sqlalchemy.orm')]: del sys.modules[name]\n"
        "h = install(FastAPI(), enabled='ON', show_banner=False, runtime_journal_sources=('orm',))\n"
        "print('sqlalchemy.orm' in sys.modules, sqla.following_sessions(h.context))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False, cwd=tmp_path
    )
    assert done.stdout.split() == ["False", "False"]


def test_the_insights_say_why_the_source_is_not_recorded(monkeypatch: pytest.MonkeyPatch):
    def reason(handle: Any) -> str:
        checks = insights_service(handle.context).report()["checks"]
        return str(next(c for c in checks if c["kind"] == "slow-flush")["reason"])

    handle = _install()
    assert "listener is not armed" not in reason(handle)
    handle.context.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    assert "listener is not armed" in reason(handle)
    assert "SHARPIT_SQL_TRACE_ENABLED=false" in reason(_install(sql_trace_enabled=False))
    sqla.detach_all()
    loaded = sys.modules["sqlalchemy.orm"]
    monkeypatch.delitem(sys.modules, "sqlalchemy.orm")  # an application that uses SQLAlchemy Core only
    handle = _install()
    assert "sqlalchemy.orm is not imported" in reason(handle)
    monkeypatch.setitem(sys.modules, "sqlalchemy.orm", loaded)
    assert "imported after the listeners were attached" in reason(handle)
