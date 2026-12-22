"""The ``connection`` journal event's overhead budget: what following and offering one released connection adds.

The event fires once per connection RELEASE, not per statement, so its budget is per release. "Off" detaches the pool
listener, so the budget covers the whole path (checkout hook, routing, pool name, offer), not only the offer. Rounds
alternate and the first side swaps every round, through tests/overhead.py; how to read a failure:
docs/development/overhead-budgets.md.

The engine is a file-backed ``QueuePool`` of one connection, so every checkout and release finds the pool full: the
occupancy sample takes its longest path and marks the pool each time.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

sa = pytest.importorskip("sqlalchemy")

from tests.overhead import check_budget, paired  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.sqla import connections, leases  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

BUDGET_NS = 40_000  # first number, for the owner: set from the measurement in docs/development/overhead-budgets.md
ROUNDS, PER_ROUND = 45, 100


@pytest.fixture
def handle(tmp_path: Path) -> Iterator[SharpitHandle]:
    sqla.detach_all()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'pool.db'}", pool_size=1, max_overflow=0)
    installed = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        engines=[engine],
        runtime_journal_sources=("connection",),
    )
    yield installed
    installed.uninstall_capture()
    engine.dispose()


def test_connection_journal_event_overhead_budget(handle: SharpitHandle, monkeypatch: pytest.MonkeyPatch):
    capture = handle.context.capture
    journal = capture.journal
    assert journal is not None
    engine = handle.context.engines[0]  # type: ignore[attr-defined]

    def run() -> int:
        started = time.perf_counter_ns()
        for _ in range(PER_ROUND):
            with engine.connect():
                pass
        return (time.perf_counter_ns() - started) // PER_ROUND

    run()  # warm the pool and the first-connect work
    # the timed path samples a bounded queue pool at each checkout and release, and finds it full every time
    marks, sampled = leases.marks_of(engine.pool), 0
    sample = leases.PoolMarks.sample

    def counted_sample(self: leases.PoolMarks) -> None:
        nonlocal sampled
        before = self.full_ns
        sample(self)
        sampled += self.full_ns > before

    with monkeypatch.context() as patch:
        patch.setattr(leases.PoolMarks, "sample", counted_sample)
        run()
    assert marks.maximum == 1
    assert sampled == 2 * PER_ROUND

    def listen(armed: bool) -> None:
        for name, fn in (("checkout", connections.checkout), ("checkin", connections.checkin)):
            present = sa.event.contains(sa.pool.Pool, name, fn)
            if armed and not present:
                sa.event.listen(sa.pool.Pool, name, fn)
            elif present and not armed:
                sa.event.remove(sa.pool.Pool, name, fn)

    def on() -> int:
        listen(True)
        return run()

    def off() -> int:
        listen(False)
        return run()

    try:
        result = paired(off, on, ROUNDS)
    finally:
        listen(True)
    assert len(journal.records("connection")) > 0
    check_budget("connection journal event per release", result, BUDGET_NS, "µs", 1000)
