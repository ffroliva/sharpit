"""The ``orm`` journal event's overhead budget: what metering one ORM session of one request adds.

The unit is a session that adds an entity, commits, reads it back in a second transaction and closes: two flushes' worth
of session events, three statements and one offered event. "Off" removes the session listeners, so the budget covers the
whole path (state, stack walk, statement times, offer). Rounds alternate and the first side swaps every round, through
tests/overhead.py; how to read a failure: docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy import orm  # noqa: E402
from tests.overhead import check_budget, paired  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.sqla import session_events  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

BUDGET_NS = 400_000  # first number, for the owner: set from the measurement in docs/development/overhead-budgets.md
ROUNDS, PER_ROUND = 45, 10


class Base(orm.DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "item"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String)


@pytest.fixture
def handle() -> Iterator[SharpitHandle]:
    sqla.detach_all()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    Base.metadata.create_all(engine)
    installed = install(FastAPI(), enabled="ON", show_banner=False, engines=[engine], runtime_journal_sources=("orm",))
    yield installed
    installed.uninstall_capture()
    engine.dispose()


def test_orm_journal_event_overhead_budget(handle: SharpitHandle):
    ctx = handle.context
    journal = ctx.capture.journal
    assert journal is not None
    engine = ctx.engines[0]  # type: ignore[attr-defined]

    def run() -> int:
        started = time.perf_counter_ns()
        for n in range(PER_ROUND):
            info = RequestInfo(str(n), ctx.context_id, "GET", "/x", None, 0, None)
            token = REQUEST.set(info)
            with orm.Session(engine) as session:
                item = Item(name="a")
                session.add(item)
                session.commit()
                session.refresh(item)
                session.delete(item)  # the table stays empty, so no round reads more than the one before
                session.commit()
            REQUEST.reset(token)
            info.call_returned = True
            sqla.publish_request(ctx, info)
        return (time.perf_counter_ns() - started) // PER_ROUND

    run()  # warm the compiled statements
    (*_, event) = journal.records("orm")
    assert event["statements"] == 3
    assert event["flushes"] == 2
    offered = len(journal.records("orm"))

    def on() -> int:
        session_events.sync(sa, wanted=True)
        return run()

    def off() -> int:
        session_events.sync(sa, wanted=False)
        return run()

    try:
        result = paired(off, on, ROUNDS)
    finally:
        session_events.sync(sa, wanted=True)
    assert len(journal.records("orm")) > offered
    check_budget("orm journal event per session", result, BUDGET_NS, "µs", 1000)
