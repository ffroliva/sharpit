"""The ``orm`` journal event: one per ORM session and request (BootUI ``OrmPayload``, ``OrmSessionEvents``)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import subprocess
import sys
import threading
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
from sharpit.engine.capture.orm_journal import MAX_TIMELINE_FLUSHES, FlushKind, FlushWindow, SessionMeter  # noqa: E402
from sharpit.engine.capture.request_journal.timeline import orm_flushes  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.sqla import session_events  # noqa: E402
from sharpit.fastapi.capture import HOOK_SQLA_LISTENERS  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

FIELDS = {
    "source", "epochMillis", "durationNanos", "traceId", "thread", "requestId", "failedOrSlow", "persistenceUnit",
    "statements", "statementNanos", "connectionAcquisitions", "maxPoolAcquisitions", "acquisitionNanos", "flushes",
    "commitFlushes", "flushNanos", "partialFlushes", "partialFlushNanos", "dirtyEntities", "entitiesInContext",
    "entitiesLowerBound", "wrote", "flushTimeline", "statementsIncomplete", "unknownFlushes", "unknownFlushNanos",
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
    started = time.perf_counter_ns()
    return RequestInfo(request_id, handle.context.context_id, "GET", "/x", None, started, None, **fields)


@contextmanager
def _inside(info: RequestInfo) -> Generator[None]:
    token = REQUEST.set(info)
    try:
        yield
    finally:
        REQUEST.reset(token)


def _end(handle: Any, info: RequestInfo) -> None:
    info.call_returned = True  # as the capture middleware ends a request
    sqla.publish_request(handle.context, info)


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
        state = session_events._states[session]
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

    assert real(Frame()).name == "UNKNOWN"  # type: ignore[arg-type]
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


def test_nothing_is_written_into_the_sessions_info():
    handle = _install()
    with _request(handle), orm.Session(handle.engine, info={"tenant": "a"}) as session:
        session.add(Item(name="a"))
        session.commit()
        assert session.info == {"tenant": "a"}
    assert _only(handle)["statements"] == 1


def test_a_session_made_with_the_info_of_another_has_its_own_event():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as first:
        first.execute(sa.text("select 1"))
        with orm.Session(handle.engine, info=first.info) as second:
            second.execute(sa.text("select 1"))
    assert [event["statements"] for event in _records(handle)] == [1, 1]


UNKNOWN_WHEN_INCOMPLETE = (
    "statements", "statementNanos", "connectionAcquisitions", "maxPoolAcquisitions", "flushNanos", "partialFlushes",
    "partialFlushNanos", "unknownFlushNanos",
)  # fmt: skip


@pytest.mark.parametrize("nested", [False, True], ids=["flush", "savepoint"])
def test_a_transaction_open_before_the_listeners_has_unknown_statements(nested: bool):
    handle = _install()
    wiring = handle.context.capture.wiring
    with orm.Session(handle.engine) as session:
        wiring.suspend_hook(HOOK_SQLA_LISTENERS)
        session.execute(sa.text("select 1"))
        wiring.resume_hook(HOOK_SQLA_LISTENERS)
        with _request(handle):
            if nested:
                session.begin_nested()
                session.execute(sa.text("select 1"))  # the savepoint begins before any flush
            session.add(Item(name="a"))
            session.flush()
            session.commit()
            session.execute(sa.text("select 2"))  # a transaction seen whole does not make the event complete again
    event = _only(handle)
    assert event["flushes"] == 1
    assert event.get("statementsIncomplete") is True
    assert {key: event.get(key, "absent") for key in UNKNOWN_WHEN_INCOMPLETE} == dict.fromkeys(UNKNOWN_WHEN_INCOMPLETE)
    assert [flush["durationNanos"] for flush in event["flushTimeline"]] == [None]
    with _request(handle, "later"):
        session.execute(sa.text("select 1"))
    session.close()
    assert _records(handle)[-1]["statements"] == 1  # the next transaction, in a request of its own


@pytest.mark.parametrize("first_work", ["flush", "execute", "savepoint", "connection", "no net change"])
def test_a_transaction_seen_whole_has_complete_statements(first_work: str):
    handle = _install()
    with orm.Session(handle.engine) as session:
        session.add(Item(name="kept"))
        session.commit()
    with _request(handle), handle.engine.connect() as connection:
        session = orm.Session(connection if first_work == "connection" else handle.engine)
        if first_work == "execute":
            session.execute(sa.text("select 1"))
        elif first_work == "savepoint":
            session.begin_nested()
        elif first_work == "no net change":
            item = session.scalars(sa.select(Item)).one()
            item.name = "other"
            item.name = "kept"
            session.flush()
        session.add(Item(name="a"))
        session.commit()
        session.close()
    event = _records(handle)[-1]
    # a savepoint is two statements: SAVEPOINT and RELEASE
    assert event["statements"] == {"execute": 2, "no net change": 2, "savepoint": 3}.get(first_work, 1)
    assert event.get("statementsIncomplete") is False


def test_statements_on_a_connection_that_two_sessions_share_are_charged_to_neither():
    handle = _install()
    with _request(handle), handle.engine.connect() as connection:
        first, second = orm.Session(connection), orm.Session(connection)
        first.execute(sa.text("select 1"))
        second.execute(sa.text("select 2"))
        second.close()
        first.execute(sa.text("select 3"))
        first.close()
    events = _records(handle)
    assert [event["statements"] for event in events] == [None, None]
    assert [event["statementsIncomplete"] for event in events] == [True, True]
    assert [event["wrote"] for event in events] == [None, None]


def test_the_end_of_one_session_leaves_the_connection_to_the_other():
    handle = _install()
    with _request(handle), handle.engine.connect() as connection:
        first, second = orm.Session(connection), orm.Session(connection)
        first.execute(sa.text("select 1"))
        second.connection()  # its transaction begins and ends, and it executes nothing
        second.close()
        first.execute(sa.text("select 2"))
        first.close()
    event = _only(handle)
    assert event["statements"] == 2
    assert event["statementsIncomplete"] is False


def test_sessions_that_use_one_connection_in_turn_have_their_own_statements():
    handle = _install()
    with _request(handle), handle.engine.connect() as connection:
        for count in (1, 2):
            with orm.Session(connection) as session:
                for _ in range(count):
                    session.execute(sa.text("select 1"))
    assert [event["statements"] for event in _records(handle)] == [1, 2]


def test_a_request_that_stays_open_publishes_each_session_once_it_is_gone():
    handle = _install()
    with _request(handle) as info:
        for poll in range(3):  # an event stream that opens a session for every poll
            with orm.Session(handle.engine) as session:
                session.execute(sa.text("select 1"))
                session.commit()
                session.execute(sa.text("select 2"))  # a second transaction is the same session, as in BootUI
            del session
            assert len(_records(handle)) == poll
        assert len(info.orm_sessions) == 1
    assert [event["statements"] for event in _records(handle)] == [2, 2, 2]


def test_sessions_over_the_limit_of_a_request_are_left_out_and_counted_once_each(monkeypatch: pytest.MonkeyPatch):
    handle = _install()
    monkeypatch.setattr(session_events, "MAX_SESSIONS", 2, raising=False)
    sessions = [orm.Session(handle.engine) for _ in range(4)]
    with _request(handle):
        for session in sessions:
            session.execute(sa.text("select 1"))
            session.execute(sa.text("select 2"))
    assert [event["statements"] for event in _records(handle)] == [2, 2]
    assert handle.context.capture.journal.status()["dropped"].get("orm") == 2
    for session in sessions:
        session.close()


def test_a_session_left_out_of_a_request_stays_out_when_another_one_is_gone(monkeypatch: pytest.MonkeyPatch):
    handle = _install()
    monkeypatch.setattr(session_events, "MAX_SESSIONS", 1)
    with _request(handle):
        kept, left_out = orm.Session(handle.engine), orm.Session(handle.engine)
        kept.execute(sa.text("select 1"))
        left_out.execute(sa.text("select 1"))
        kept.close()
        del kept
        for _ in range(3):  # its event would hold these only, and call them all it did
            left_out.execute(sa.text("select 2"))
    assert [event["statements"] for event in _records(handle)] == [1]
    assert handle.context.capture.journal.status()["dropped"].get("orm") == 1
    left_out.close()


def _wrap_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    real = orm.Session.flush

    def traced(self: Any, objects: Any = None) -> None:
        real(self, objects)

    monkeypatch.setattr(orm.Session, "flush", traced)


def test_a_flush_behind_a_wrapper_of_another_name_has_an_unknown_origin(monkeypatch: pytest.MonkeyPatch):
    handle = _install()
    _wrap_flush(monkeypatch)
    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="auto"))
        session.execute(sa.select(Item)).all()
        session.add(Item(name="commit"))
        session.commit()
    event = _only(handle)
    assert event.get("unknownFlushes") == 2
    assert event["unknownFlushNanos"] > 0
    assert (event["flushes"], event["commitFlushes"], event["partialFlushes"]) == (0, 0, 0)
    assert [flush["auto"] for flush in event["flushTimeline"]] == [None, None]
    assert [item["label"] for item in orm_flushes(event, 0)] == ["Flush of unknown origin"] * 2


def test_a_flush_the_application_calls_from_a_deep_stack_is_explicit():
    handle = _install()

    def deep(session: Any, frames: int) -> None:
        if frames:
            deep(session, frames - 1)
        else:
            session.flush()

    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        deep(session, 2 * session_events.MAX_FRAMES)
    event = _only(handle)
    assert event["flushes"] == 1
    assert event.get("unknownFlushes") == 0


def test_only_the_first_flushes_are_on_the_timeline_and_all_are_counted():
    meter = SessionMeter("r-cap")
    for _ in range(MAX_TIMELINE_FLUSHES + 1):
        meter.flush_ended(FlushWindow(meter, FlushKind.EXPLICIT), time.perf_counter_ns(), 0)
    event: Any = meter.event()
    assert len(event["flushTimeline"]) == MAX_TIMELINE_FLUSHES
    assert event["flushes"] == MAX_TIMELINE_FLUSHES + 1


def test_a_flush_shorter_than_its_statements_has_no_time_of_its_own():
    meter = SessionMeter("r-clamp")
    window = FlushWindow(meter, FlushKind.EXPLICIT)
    meter.statement(10**12, True)
    meter.flush_ended(window, time.perf_counter_ns(), 0)
    event: Any = meter.event()
    assert event["flushNanos"] == 0


def test_without_the_private_map_a_connection_counts_as_acquired_and_the_transaction_as_missed():
    class Session:
        def get_transaction(self) -> object:
            return object()  # a transaction whose connections cannot be read

    assert session_events._acquired(object(), object()) is True
    assert session_events._state(Session()).missed is True


def test_the_mark_of_a_session_from_before_a_gap_opens_no_meter():
    handle = _install()
    wiring = handle.context.capture.wiring
    with orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
        wiring.suspend_hook(HOOK_SQLA_LISTENERS)
        wiring.resume_hook(HOOK_SQLA_LISTENERS)
        with _inside(info := _info(handle)):
            session.execute(sa.text("select 2"))
        assert info.orm_sessions == {}


def test_a_failure_to_publish_never_changes_the_response_or_loses_the_request(monkeypatch: pytest.MonkeyPatch):
    handle = _install(("orm", "http"))
    calls: list[object] = []

    def broken(*args: object) -> None:
        calls.append(args)
        raise RuntimeError("broken")

    @handle.host.get("/items")
    def items() -> int:
        with orm.Session(handle.engine) as session:
            return session.execute(sa.text("select 1")).scalar_one()

    monkeypatch.setattr(sqla, "publish_request", broken)
    with TestClient(handle.host, client=("127.0.0.1", 50000)) as client:
        assert client.get("/items").json() == 1
    assert len(calls) == 1
    assert len(handle.context.capture.journal.records("http")) == 1


def test_a_session_of_two_installs_outside_a_request_is_in_the_journal_of_each():
    ours, theirs = _install(), _install()
    with orm.Session(ours.engine) as session:
        session.execute(sa.text("select 1"))
        session.execute(sa.text("select 1"), bind_arguments={"bind": theirs.engine})
    assert [event["statements"] for event in _records(ours)] == [2]
    assert [event["statements"] for event in _records(theirs)] == [2]


def test_sessions_of_two_threads_of_a_request_do_not_mix():
    handle = _install()
    barrier = threading.Barrier(2)

    def work(statements: int) -> None:
        engine = sa.create_engine("sqlite://")
        with orm.Session(engine) as session:
            barrier.wait(timeout=30)
            for _ in range(statements):
                session.execute(sa.text("select 1"))
        engine.dispose()

    with _request(handle):
        threads = [threading.Thread(target=contextvars.copy_context().run, args=(work, count)) for count in (20, 30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    assert sorted(event["statements"] for event in _records(handle)) == [20, 30]


def test_a_session_closed_during_its_flush_ends_the_measurement():
    handle = _install()
    with _request(handle), orm.Session(handle.engine) as session:

        def close(target: Any, context: Any) -> None:
            target.close()

        sa.event.listen(session, "after_flush", close, once=True)
        session.add(Item(name="a"))
        with contextlib.suppress(sa.exc.SQLAlchemyError):
            session.flush()
        assert session_events._states[session].flush is None
        session.close()
        session.add(Item(name="b"))
        session.commit()
    event = _only(handle)
    assert event["flushes"] == 2
    assert event["commitFlushes"] == 1
    assert event["statements"] == 2


def test_a_two_phase_commit_is_measured_with_the_statements_of_its_two_phases(monkeypatch: pytest.MonkeyPatch):
    handle = _install()
    dialect = handle.engine.dialect
    # SQLite has no two-phase commit: as PostgreSQL's dialect, which sends each phase as a statement
    monkeypatch.setattr(dialect, "do_begin_twophase", lambda connection, xid: None)
    monkeypatch.setattr(dialect, "do_prepare_twophase", lambda conn, xid: conn.exec_driver_sql("select 1"))
    monkeypatch.setattr(dialect, "do_commit_twophase", lambda conn, *_, **__: conn.exec_driver_sql("select 2"))
    with _request(handle), orm.Session(handle.engine, twophase=True) as session:
        session.add(Item(name="a"))
        session.commit()
    event = _only(handle)
    assert (event["commitFlushes"], event["connectionAcquisitions"], event["statements"]) == (1, 1, 3)
    assert event["statementsIncomplete"] is False


def _select_tenant(session: Any, transaction: Any, connection: Any) -> None:
    """A listener of the application, as one that sends ``SET LOCAL`` for row level security."""
    connection.execute(sa.text("select 'tenant'"))


@contextmanager
def _after_begin(target: Any, listener: Any, **options: Any) -> Generator[None]:
    sa.event.listen(target, "after_begin", listener, **options)
    try:
        yield
    finally:
        sa.event.remove(target, "after_begin", listener)


def _panel_off_and_on(handle: Any) -> None:
    handle.context.capture.wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    handle.context.capture.wiring.resume_hook(HOOK_SQLA_LISTENERS)


@pytest.mark.parametrize("resumed", [False, True], ids=["installed", "resumed"])
@pytest.mark.parametrize("of", ["Session", "sessionmaker"])
def test_a_statement_of_an_earlier_after_begin_listener_of_the_application_is_the_sessions(of: str, resumed: bool):
    maker = orm.sessionmaker()
    with _after_begin(orm.Session if of == "Session" else maker, _select_tenant):
        handle = _install()
        if resumed:
            _panel_off_and_on(handle)
        with _request(handle), maker(bind=handle.engine) as session:
            for _ in range(2):  # two transactions, each with a statement of the listener
                session.execute(sa.text("select 1"))
                session.commit()
    event = _only(handle)
    assert event["statements"] == 4
    assert event["statementsIncomplete"] is False


def test_statements_are_incomplete_when_a_listener_of_the_application_runs_before_sharpits():
    handle = _install()
    with (
        _after_begin(orm.Session, _select_tenant, insert=True),
        _request(handle),
        orm.Session(handle.engine) as session,
    ):
        session.execute(sa.text("select 1"))
    event = _only(handle)
    assert event["statements"] is None
    assert event["statementsIncomplete"] is True
    with _request(handle, "later"), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
    assert _records(handle)[-1]["statements"] == 1


def test_an_after_begin_listener_of_the_application_that_raises_is_not_affected():
    error = RuntimeError("no tenant")

    def refuse(session: Any, transaction: Any, connection: Any) -> None:
        raise error

    query = sa.text("select 1")
    with _after_begin(orm.Session, refuse):
        handle = _install()
        with _request(handle), handle.engine.connect() as connection:
            with orm.Session(connection) as session:
                with pytest.raises(RuntimeError) as raised:
                    session.execute(query)
                assert raised.value is error
            assert not hasattr(connection, session_events.OWNER)
    with _request(handle, "later"), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
    assert [(event["requestId"], event["statements"]) for event in _records(handle)] == [("later", 1)]


@pytest.mark.parametrize("seen", [True, False], ids=["seen", "unseen"])
def test_a_request_that_began_before_the_listeners_came_back_has_unknown_statements(seen: bool):
    handle = _install()
    wiring = handle.context.capture.wiring
    with _request(handle), orm.Session(handle.engine) as session:
        if not seen:
            wiring.suspend_hook(HOOK_SQLA_LISTENERS)
        for _ in range(3):
            session.execute(sa.text("select 1"))
        session.commit()
        if seen:
            wiring.suspend_hook(HOOK_SQLA_LISTENERS)
        wiring.resume_hook(HOOK_SQLA_LISTENERS)
        for _ in range(2):
            session.execute(sa.text("select 2"))
    event = _only(handle)
    assert event["statements"] is None
    assert event["statementsIncomplete"] is True
    with _request(handle, "later"), orm.Session(handle.engine) as session:
        session.execute(sa.text("select 1"))
    assert _records(handle)[-1]["statements"] == 1


def _leak(connection: Any) -> None:
    """A session that begins a transaction on the application's connection and is dropped without ``close()``."""
    session = orm.Session(connection)
    session.execute(sa.text("select 1"))
    gone = weakref.ref(session)
    del session
    gc.collect()  # a session and its transaction hold each other
    assert gone() is None


def test_a_session_dropped_without_close_leaves_the_connection_to_the_next_one():
    handle = _install()
    with handle.engine.connect() as connection:
        for request_id in ("one", "two", "three"):
            with _request(handle, request_id):
                _leak(connection)
            assert len(getattr(connection, session_events.OWNER)) == 1
        with _request(handle, "next"), orm.Session(connection) as session:
            session.execute(sa.text("select 1"))
            assert len(getattr(connection, session_events.OWNER)) == 1
        assert not hasattr(connection, session_events.OWNER)
    events = [(event["requestId"], event["statements"]) for event in _records(handle)]
    assert events == [("one", 1), ("two", 1), ("three", 1), ("next", 1)]


def test_a_statement_after_a_session_was_dropped_without_close_is_not_the_sessions():
    handle = _install()
    with handle.engine.connect() as connection:
        with _request(handle, "leaks"):
            _leak(connection)
        with _request(handle, "core"):
            connection.execute(sa.text("select 2"))
        assert [event["requestId"] for event in _records(handle)] == ["leaks"]
        assert not hasattr(connection, session_events.OWNER)  # later statements pay the one lookup again


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_a_transaction_that_core_ends_after_a_session_was_dropped_without_close_is_not_the_sessions(finish: str):
    handle = _install(("orm", "transaction"))
    with handle.engine.connect() as connection:
        _leak(connection)
        getattr(connection, finish)()
        assert not hasattr(connection, session_events.OWNER)
        with orm.Session(connection) as session:
            session.execute(sa.text("select 1"))
            getattr(session, finish)()
    journal = handle.context.capture.journal
    assert [event["ormSession"] for event in journal.records("transaction")] == [False, True]


def test_a_session_that_outlives_the_one_it_shared_the_connection_with_has_the_later_statements():
    handle = _install()
    with handle.engine.connect() as connection:
        shared = orm.Session(connection)
        shared.connection()
        _leak(connection)
        with _request(handle, "alone"):
            shared.execute(sa.text("select 1"))
        shared.close()
    assert [event["statements"] for event in _records(handle) if event["requestId"] == "alone"] == [1]


def test_a_flush_that_an_unknown_function_of_sqlalchemys_session_module_calls_has_an_unknown_origin():
    handle = _install()
    renamed: dict[str, Any] = {"__name__": "sqlalchemy.orm.session"}
    exec("def _flush_before_query(session):\n    session.flush()\n", renamed)
    with _request(handle), orm.Session(handle.engine) as session:
        session.add(Item(name="a"))
        renamed["_flush_before_query"](session)
        session.add(Item(name="b"))
        session.begin_nested()  # flushes from the same module, and is the application's own call
    event = _only(handle)
    assert (event["unknownFlushes"], event["flushes"]) == (1, 1)


def test_a_transaction_whose_connections_have_another_layout_counts_as_missed():
    class Transaction:
        _connections = {"engine": None}

    class Session:
        def get_transaction(self) -> object:
            return Transaction()

    session = Session()
    with contextlib.suppress(TypeError):  # the listener reports it
        session_events._state(session)
    assert session_events._state(session).missed is True


def test_a_session_that_joins_while_the_request_is_published_loses_no_other():
    handle = _install()
    info = _info(handle)

    class Joined(SessionMeter):
        __slots__ = ()

        def event(self) -> dict[str, object] | None:
            sessions[session_events.SessionState(handle)] = SessionMeter("r1")  # as a thread that is still at work
            return super().event()

    sessions = info.orm_sessions
    for _ in range(2):
        meter = sessions[session_events.SessionState(handle)] = Joined("r1")
        meter.statement(1, False)
    with contextlib.suppress(RuntimeError):  # the end of a request reports it
        _end(handle, info)
    assert len(_records(handle)) == 2
