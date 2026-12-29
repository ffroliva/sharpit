"""The ``orm`` journal event's overhead budget: what metering one ORM session of one request adds.

The unit is a session that adds an entity, commits, reads it back in a second transaction and closes: two flushes' worth
of session events, three statements and one offered event. "Off" removes the session listeners, so the budget covers the
whole path (state, stack walk, statement times, offer).

Method: rounds of one session alternate and the first side swaps every round, through tests/overhead.py, while the Live
Activity feed is read. Each "on" round is compared with the "off" round beside it, and the overhead is the median of
these differences: a busy stretch slows both rounds of a pair, where a difference of two minimums can take them from
different stretches. A busy machine slows the session and its listeners alike, so the limit is also a share of the time
the session takes without them: a doubled overhead breaks that share on a quiet and on a busy machine. How to read a
failure: docs/development/overhead-budgets.md.

The number of Python calls that the metering adds has a limit of its own. It is the same on every machine and on every
supported interpreter, so it shows a slow growth long before the time does.
"""

from __future__ import annotations

import statistics
import sys
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy import orm  # noqa: E402
from tests.fastapi.test_sql_trace_overhead import BUDGET_NS as STATEMENT_BUDGET_NS  # noqa: E402
from tests.overhead import Paired, check_budget, paired, paired_reading, python_calls  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.sqla import session_events  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

BUDGET_NS = 400_000
SHARE = 0.17  # of the session's own time: measured 0.10 to 0.13, and 0.23 to 0.27 with the listeners' cost doubled
ROUNDS = 600
CALLS = 115  # Python calls added to one session: 111 on Python 3.12, 3.13 and 3.14 (SQLAlchemy 2.0.38 and 2.1.6)
STATEMENT_ROUNDS, STATEMENTS = 45, 100
STATEMENT_CALLS = 29  # sharpit's own for one statement of a session, on Python 3.13 and 3.14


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


def _one_session(ctx: Any, engine: Any) -> Callable[[], int]:
    def run() -> int:
        started = time.perf_counter_ns()
        info = RequestInfo("r", ctx.context_id, "GET", "/x", None, started, None)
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
        return time.perf_counter_ns() - started

    return run


def test_orm_journal_event_overhead_budget(handle: SharpitHandle):
    ctx = handle.context
    journal = ctx.capture.journal
    assert journal is not None
    engine = ctx.engines[0]  # type: ignore[attr-defined]

    run = _one_session(ctx, engine)
    run()  # warm the compiled statements
    (event,) = journal.records("orm")
    assert event["statements"] == 3
    assert event["flushes"] == 2

    def on() -> int:
        session_events.sync(sa, wanted=True)
        return run()

    def off() -> int:
        session_events.sync(sa, wanted=False)
        return run()

    try:
        result = paired_reading(lambda: journal, off, on, ROUNDS)
    finally:
        session_events.sync(sa, wanted=True)
    assert len(journal.records("orm")) > 1
    budget = min(BUDGET_NS, SHARE * statistics.median(result.off))
    check_budget("orm journal event per session", PairedRounds(result.off, result.on), budget, "µs", 1000)


def test_the_python_calls_that_metering_adds_to_a_session(handle: SharpitHandle, monkeypatch: pytest.MonkeyPatch):
    # with OpenTelemetry imported, by another test or by the application, the trace id takes a few calls of its own
    monkeypatch.delitem(sys.modules, "opentelemetry.trace", raising=False)
    ctx = handle.context
    run = _one_session(ctx, ctx.engines[0])  # type: ignore[attr-defined]
    run()  # warm the compiled statements
    try:
        session_events.sync(sa, wanted=False)
        off = python_calls(run)
        session_events.sync(sa, wanted=True)
        added = python_calls(run) - off
    finally:
        session_events.sync(sa, wanted=True)
    assert added > 0  # the listeners ran
    assert added <= CALLS, f"metering one ORM session adds {added} Python calls, limit {CALLS}"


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
    result = paired(run, on, STATEMENT_ROUNDS)
    assert len(journal.records("orm")) == STATEMENT_ROUNDS + 1
    check_budget(
        "SQL listener per statement of a session", PairedRounds(result.off, result.on), STATEMENT_BUDGET_NS, "µs", 1000
    )


def test_the_python_calls_of_a_statement_of_a_session(handle: SharpitHandle):
    """The same on every machine, so it shows a slower listener where the time above depends on the runner. The journal
    of this file takes no ``sql`` event: a statement builds none."""
    ctx = handle.context
    statement = sa.text("select * from (select 1 as n) where n = :n")
    token = REQUEST.set(RequestInfo("r", ctx.context_id, "GET", "/x", None, time.perf_counter_ns(), None))
    try:
        with orm.Session(ctx.engines[0]) as session:  # type: ignore[attr-defined]
            session.execute(statement, {"n": 0})  # the transaction begins, the caches are warm
            added = python_calls(lambda: session.execute(statement, {"n": 1}), of_sharpit=True)
    finally:
        REQUEST.reset(token)
    assert added > 0  # the listeners ran
    assert added <= STATEMENT_CALLS, f"a statement of a session enters {added} functions of sharpit"
