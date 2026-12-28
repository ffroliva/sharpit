"""The ``sql`` journal event's overhead budget: what offering it adds to a recorded statement (3 to 9 µs measured).

Rounds alternate and the first side swaps every round, through tests/overhead.py; how to read a failure:
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator

import pytest

sa = pytest.importorskip("sqlalchemy")

from tests.overhead import check_budget, paired, paired_reading  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.capture.journal import RuntimeJournal  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

# first number, for the owner: measured 2026-11-12 over five paired runs, -n 0: 7.4 to 12.3 µs; round 2: 3.4 to 8.8 µs
BUDGET_NS = 25_000
ROUNDS, PER_ROUND = 45, 200
FULL_RING = 64  # a ring that is full: every offered statement evicts one, and the evicted event names a request


@pytest.fixture
def handle() -> Iterator[SharpitHandle]:
    sqla.detach_all()
    installed = install(FastAPI(), enabled="ON", show_banner=False, engines=[sa.create_engine("sqlite://")])
    yield installed
    installed.uninstall_capture()


def test_sql_journal_event_overhead_budget(handle: SharpitHandle):
    _sql_journal_event_budget(handle, read=False)


def test_sql_journal_event_overhead_budget_with_a_feed_reader(handle: SharpitHandle):
    """S22: the same budget while the Live Activity feed reads the journal every 50 ms."""
    _sql_journal_event_budget(handle, read=True)


def test_sql_journal_event_overhead_budget_on_the_serving_loop(handle: SharpitHandle):
    """The same budget for a statement of an ``async def`` endpoint: its event says that it held the loop."""

    async def served() -> None:
        handle.context.capture.loop = asyncio.get_running_loop()
        _sql_journal_event_budget(handle, read=False, on_loop=True)

    asyncio.run(served())


def _sql_journal_event_budget(handle: SharpitHandle, *, read: bool, on_loop: bool | None = None) -> None:
    capture = handle.context.capture
    journal = capture.journal
    assert journal is not None
    statement = sa.text("select * from (select 1 as n) where n = :n")

    def run(conn: object) -> int:
        started = time.perf_counter_ns()
        for i in range(PER_ROUND):
            conn.execute(statement, {"n": i})  # type: ignore[attr-defined]
        return (time.perf_counter_ns() - started) // PER_ROUND

    with handle.context.engines[0].connect() as conn:  # type: ignore[attr-defined]
        run(conn)  # warm the statement cache and the normaliser cache

        def on() -> int:
            capture.journal = journal
            return run(conn)

        def off() -> int:
            capture.journal = None
            return run(conn)

        try:
            result = paired_reading((lambda: journal) if read else None, off, on, ROUNDS)
        finally:
            capture.journal = journal
    assert len(journal.records("sql")) > 0
    assert {event["onEventLoop"] for event in journal.records("sql")} == {on_loop}  # None: no loop serves the app
    case = ", feed read" if read else ", on the serving loop" if on_loop else ""
    check_budget("SQL journal event per statement" + case, result, BUDGET_NS, "µs", 1000)


def test_sql_journal_event_overhead_budget_on_a_full_ring(handle: SharpitHandle):
    """The same budget when every offer evicts an event of a request (the loss-horizon path of ``_append``)."""
    capture = handle.context.capture
    original = capture.journal
    assert original is not None
    full = RuntimeJournal(max_events=FULL_RING, sources=("sql",))
    statement = sa.text("select * from (select 1 as n) where n = :n")
    token = REQUEST.set(RequestInfo("r-full", handle.context.context_id, "GET", "/x", None, 0, None))

    def run(conn: object) -> int:
        started = time.perf_counter_ns()
        for i in range(PER_ROUND):
            conn.execute(statement, {"n": i})  # type: ignore[attr-defined]
        return (time.perf_counter_ns() - started) // PER_ROUND

    try:
        with handle.context.engines[0].connect() as conn:  # type: ignore[attr-defined]
            capture.journal = full
            run(conn)  # fills the ring and warms the caches

            def on() -> int:
                capture.journal = full
                return run(conn)

            def off() -> int:
                capture.journal = None
                return run(conn)

            result = paired(off, on, ROUNDS)
    finally:
        capture.journal = original
        REQUEST.reset(token)
    assert full.status()["evictedEvents"] > 0
    assert getattr(full, "_loss_horizon", 0) is not None  # the evicted events named a request (the base has no horizon)
    check_budget("SQL journal event per statement, full ring", result, BUDGET_NS, "µs", 1000)
