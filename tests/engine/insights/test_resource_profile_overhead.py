"""The cost of one reading of the resource profile's sampler, which runs only while a session does.

``tick`` holds the interpreter's lock on the sampler's own thread, so what it takes is time the host does not have, once
every 50 ms. "Off" is an empty call, "on" is the production ``StackSamples.tick`` over real threads, each with a stack
of 40 frames below it. See docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest
from tests.overhead import check_budget, paired

from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.resource_profile.sampler import PERIOD_SECONDS

DEPTH = 40
READINGS = 20
ROUNDS = 41
BUSY_BUDGET = 550e-6
WAITING_BUDGET = 250e-6


def _deep(depth: int, wait: Callable[[], object]) -> None:
    if depth:
        _deep(depth - 1, wait)
    else:
        wait()


@pytest.fixture
def threads(request: pytest.FixtureRequest) -> Iterator[int]:
    """Threads that stay in one place: in a lock's C call, which counts as not waiting, or in ``Event.wait``."""
    busy, waiting = request.param
    lock, event = threading.Lock(), threading.Event()
    lock.acquire()

    def hold() -> None:
        with lock:
            pass

    waits = [hold] * busy + [event.wait] * waiting
    started = [threading.Thread(target=_deep, args=(DEPTH, wait), daemon=True) for wait in waits]
    for thread in started:
        thread.start()
    time.sleep(0.05)
    assert threading.active_count() > len(started)
    yield busy
    lock.release()
    event.set()
    for thread in started:
        thread.join()


def _per_reading(read: Callable[[], None]) -> Callable[[], float]:
    def timed() -> float:
        start = time.perf_counter()
        for _ in range(READINGS):
            read()
        return (time.perf_counter() - start) / READINGS

    return timed


@pytest.mark.parametrize(
    ("threads", "name", "budget"),
    [((10, 0), "10 busy threads", BUSY_BUDGET), ((0, 100), "100 waiting threads", WAITING_BUDGET)],
    indirect=["threads"],
)
def test_one_reading_of_the_stacks_is_within_its_budget(threads: int, name: str, budget: float) -> None:
    samples = StackSamples("ctx", lambda: None)
    result = paired(_per_reading(lambda: None), _per_reading(samples.tick), ROUNDS)
    assert samples.outside >= threads * READINGS * ROUNDS  # the reading saw the stacks it is timed on
    check_budget(f"resource profile, one reading, {name}", result, budget, "us", 1e-6)


def test_the_period_is_the_one_the_cost_was_measured_for() -> None:
    assert PERIOD_SECONDS == 0.05
