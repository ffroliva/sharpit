"""The ``orm`` events of a set of sessions: what the journal stores, charges and shows, against a reference.

The clock moves only when a statement runs (``do_execute``) and when a flush has sent its statements, so an event does
not depend on the machine or on how often the listeners read the time. A change that makes the listeners or the journal
cheaper leaves ``session_event_records.json`` as it is. A change of the event itself writes it again:
``SHARPIT_WRITE_RECORDS=1 pytest -n 0 <this file>``.
"""

from __future__ import annotations

import asyncio
import json
import os
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy import orm  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture import journal as journal_module  # noqa: E402
from sharpit.engine.capture import orm_journal  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.sqla import listeners, session_events  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

REFERENCE = Path(__file__).with_name("session_event_records.json")


class Base(orm.DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "item"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String, unique=True)


class Other(Base):
    __tablename__ = "other"
    id = sa.Column(sa.Integer, primary_key=True)


class Clock:
    """``time`` for the modules that measure."""

    def __init__(self) -> None:
        self.now = 5_000_000_000_000

    def perf_counter_ns(self) -> int:
        return self.now

    time_ns = perf_counter_ns

    def on_statement(self, *_: Any) -> None:
        self.now += 1_000_003

    def on_flush(self, *_: Any) -> None:
        self.now += 70_001


class Host:
    """An application with two databases and its journal."""

    def __init__(self, clock: Clock, engines: list[Any]) -> None:
        self.engine, self.second = engines
        self.clock = clock
        self.handle: Any = install(
            FastAPI(),
            enabled="ON",
            show_banner=False,
            config_scan=False,
            engines=engines,
            runtime_journal_sources=("orm",),
        )
        self.journal: Any = self.handle.context.capture.journal

    def request(self, work: Callable[[], None]) -> None:
        now = self.clock.now
        info = RequestInfo("0123456789abcdef", self.handle.context.context_id, "GET", "/x", None, now, None)
        token = REQUEST.set(info)
        try:
            work()
        finally:
            REQUEST.reset(token)
            info.call_returned = True
            sqla.publish_request(self.handle.context, info)

    def session(self, *args: Any, **options: Any) -> Any:
        session = orm.Session(*(args or (self.engine,)), **options)
        sa.event.listen(session, "after_flush", self.clock.on_flush)
        return session


def _engine(clock: Clock, url: str = "sqlite://") -> Any:
    engine = sa.create_engine(url, poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    sa.event.listen(engine, "do_execute", clock.on_statement)
    sa.event.listen(engine, "do_executemany", clock.on_statement)
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    sqla.detach_all()
    clock = Clock()
    for module in (journal_module, orm_journal, listeners, session_events):
        monkeypatch.setattr(module, "time", clock)
    made = Host(clock, [_engine(clock), _engine(clock)])
    yield made
    made.handle.uninstall_capture()
    sqla.detach_all()
    made.engine.dispose()
    made.second.dispose()


def commit(host: Host) -> None:
    with host.session() as session:
        item = Item(name="a")
        session.add(item)
        session.commit()
        session.refresh(item)
        item.name = "b"
        session.commit()
        session.delete(item)
        session.commit()


def rollback(host: Host) -> None:
    with host.session() as session:
        session.add(Item(name="a"))
        session.flush()
        session.rollback()


def savepoints(host: Host) -> None:
    with host.session() as session:
        session.add(Item(name="a"))
        with session.begin_nested():
            session.add(Item(name="b"))
        undone = session.begin_nested()
        session.add(Item(name="c"))
        session.flush()
        undone.rollback()
        session.commit()


def flushes(host: Host) -> None:
    with host.session() as session:
        for number in range(20):  # more than the timeline keeps
            session.add(Item(name=f"n{number}"))
            if number % 3:
                session.flush()
            else:
                session.scalars(sa.select(Item).where(Item.name == "n0")).all()
        session.commit()


def bulk(host: Host) -> None:
    with host.session() as session:
        session.add_all([Item(name=name) for name in "abc"])
        session.execute(sa.insert(Item), [{"name": "d"}, {"name": "e"}])
        session.execute(sa.update(Item).where(Item.name == "a").values(name="z"))
        session.bulk_insert_mappings(Item, [{"name": "f"}, {"name": "g"}])
        session.execute(sa.delete(Item))
        session.commit()


def two_engines(host: Host) -> None:
    with host.session(binds={Item: host.engine, Other: host.second}) as session:
        session.add_all([Item(name="a"), Other()])
        session.commit()


def exception_in_the_middle(host: Host) -> None:
    with host.session() as session:
        session.add(Item(name="a"))
        session.commit()
        session.add(Item(name="a"))
        with pytest.raises(sa.exc.IntegrityError):
            session.commit()
        session.rollback()
        session.add(Item(name="b"))
        session.commit()


def _leave_session_with_error(session: Any) -> None:
    with session:
        raise ZeroDivisionError


def leaves_with_an_error(host: Host) -> None:
    session = host.session()
    session.add(Item(name="a"))
    session.flush()
    with pytest.raises(ZeroDivisionError):
        _leave_session_with_error(session)


def reads(host: Host) -> None:
    with host.session() as session:
        session.scalars(sa.select(Item)).all()
        session.execute(sa.text("select 1"))  # what it does is not known
    with host.session() as idle:
        idle.connection()


def shared_connection(host: Host) -> None:
    with host.engine.connect() as connection, host.session(connection) as one, host.session(connection) as two:
        one.add(Item(name="a"))
        one.flush()
        two.scalars(sa.select(Item)).all()


def asynchronous(host: Host) -> None:
    pytest.importorskip("aiosqlite")
    pytest.importorskip("greenlet")
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    async def work() -> None:
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=sa.pool.StaticPool)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sa.event.listen(engine.sync_engine, "do_execute", host.clock.on_statement)
        async with AsyncSession(engine) as session:
            sa.event.listen(session.sync_session, "after_flush", host.clock.on_flush)
            session.add(Item(name="a"))
            (await session.scalars(sa.select(Item))).all()
            session.add(Item(name="b"))
            await session.commit()
        await engine.dispose()

    asyncio.run(work())


SESSIONS = (
    commit, rollback, savepoints, flushes, bulk, two_engines, exception_in_the_middle, leaves_with_an_error, reads,
    shared_connection, asynchronous,
)  # fmt: skip


def _kept(host: Host) -> dict[str, Any]:
    """What the journal keeps (event, charged size, loss start, flag) and its counters."""
    journal = host.journal
    events = [[event, size, started, flagged] for event, size, _, started, flagged in journal._retained()]
    return {"events": events, "status": {key: value for key, value in journal.status().items() if key != "runId"}}


def _write(name: str, kept: dict[str, Any]) -> None:
    written: dict[str, Any] = json.loads(REFERENCE.read_text("utf-8")) if REFERENCE.exists() else {}
    lines = [f"{json.dumps(key)}: {json.dumps(value)}" for key, value in {**written, name: kept}.items()]
    REFERENCE.write_text("{\n" + ",\n".join(lines) + "\n}\n", "utf-8", newline="\n")


@pytest.mark.parametrize("in_request", [True, False], ids=["request", "outside"])
@pytest.mark.parametrize("work", SESSIONS, ids=lambda work: work.__name__)
def test_the_events_of_a_session_are_those_of_the_reference(host: Host, work: types.FunctionType, in_request: bool):
    host.request(lambda: work(host)) if in_request else work(host)
    name, kept = f"{work.__name__}-{'request' if in_request else 'outside'}", _kept(host)
    if os.environ.get("SHARPIT_WRITE_RECORDS"):
        _write(name, kept)
    assert kept["events"]  # the scenario was seen
    # as text: the order of the keys and the type of every value count
    assert json.dumps(kept) == json.dumps(json.loads(REFERENCE.read_text("utf-8"))[name])
    assert json.dumps(host.journal.records("orm")) == json.dumps([entry[0] for entry in kept["events"]])
