"""The ``orm`` journal event's overhead budget: what metering one ORM session of one request adds.

The unit is a session that adds an entity, commits, reads it back in a second transaction and closes: two flushes' worth
of session events, three statements and one offered event. "Off" removes the session listeners, so the budget covers the
whole path (state, stack walk, statement times, offer).

Method: rounds alternate and the first side swaps every round, through tests/overhead.py. Each "on" round is compared
with the "off" round beside it, and the overhead is the median of these differences: a busy stretch slows both rounds of
a pair, where a difference of two minimums can take them from different stretches. How to read a failure:
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Iterator

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy import orm  # noqa: E402
from tests.fastapi.test_sql_trace_overhead import BUDGET_NS as STATEMENT_BUDGET_NS  # noqa: E402
from tests.overhead import Paired, check_budget, paired  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.sqla import session_events  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

# not final: it was set on a busy machine, too wide to notice a doubling; docs/development/overhead-budgets.md
BUDGET_NS = 400_000
ROUNDS, PER_ROUND = 45, 10
STATEMENTS = 100


class PairedRounds(Paired):
    """``Paired``, with each round compared with the one beside it."""

    @property
    def overhead(self) -> float:
        return statistics.median(self._differences())

    @property
    def noise(self) -> float:
        """How far the median moves between the first and the second half of the run."""
        differences = self._differences()
        half = len(differences) // 2
        return abs(statistics.median(differences[:half]) - statistics.median(differences[half:]))

    def _differences(self) -> list[float]:
        return [on - off for off, on in zip(self.off, self.on, strict=True)]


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
            info = RequestInfo(str(n), ctx.context_id, "GET", "/x", None, time.perf_counter_ns(), None)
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
    check_budget("orm journal event per session", PairedRounds(result.off, result.on), BUDGET_NS, "µs", 1000)


def test_a_statement_of_a_session_stays_within_the_statement_budget(handle: SharpitHandle):
    """A statement that a session owns costs the statement listener and the session's meter: together no more than the
    budget of the statement listener, which is not final for the two together: it has not been measured on a quiet
    machine. "Off" has neither."""
    ctx = handle.context
    journal = ctx.capture.journal
    assert journal is not None
    engine = ctx.engines[0]  # type: ignore[attr-defined]
    statement = sa.text("select * from (select 1 as n) where n = :n")

    def run() -> int:
        info = RequestInfo("r", ctx.context_id, "GET", "/x", None, time.perf_counter_ns(), None)
        token = REQUEST.set(info)
        with orm.Session(engine) as session:
            session.connection()  # the transaction begins outside the timing
            started = time.perf_counter_ns()
            for n in range(STATEMENTS):
                session.execute(statement, {"n": n})
            took = time.perf_counter_ns() - started
        REQUEST.reset(token)
        info.call_returned = True
        sqla.publish_request(ctx, info)
        return took // STATEMENTS

    def on() -> int:
        sqla.add(ctx, statements=True, discovery=True)
        try:
            return run()
        finally:
            sqla.remove(ctx)

    on()  # warm the statement cache
    assert [event["statements"] for event in journal.records("orm")] == [STATEMENTS]
    result = paired(run, on, ROUNDS)
    assert len(journal.records("orm")) == ROUNDS + 1
    check_budget(
        "SQL listener per statement of a session", PairedRounds(result.off, result.on), STATEMENT_BUDGET_NS, "µs", 1000
    )
