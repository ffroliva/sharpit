"""The cost of one reading of the resource profile's sampler, which runs only while a session does.

``tick`` holds the interpreter's lock on the sampler's own thread, so what it takes is time the host does not have, once
every 50 ms. "Off" is an empty call, "on" is the production ``StackSamples.tick`` over real threads, each with a stack
of 40 frames below it: AnyIO workers that serve a request, whose samples take the longest way (the context and a second
look at the stack), and threads that wait. See docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator

import anyio.to_thread
import pytest
from tests.overhead import check_budget, paired

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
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
    """Threads that stay in one place: workers in a lock's C call, which counts as not waiting, or in ``Event.wait``."""
    busy, waiting = request.param
    lock, event = threading.Lock(), threading.Event()
    lock.acquire()
    entered: list[bool] = []

    def hold() -> None:
        entered.append(True)
        with lock:
            pass

    async def serve() -> None:
        REQUEST.set(RequestInfo("r1", "ctx", "GET", "/", None, 0, None))
        await asyncio.gather(*(anyio.to_thread.run_sync(_deep, DEPTH, hold) for _ in range(busy)))

    started = [threading.Thread(target=_deep, args=(DEPTH, event.wait), daemon=True) for _ in range(waiting)]
    started.append(threading.Thread(target=lambda: asyncio.run(serve()), daemon=True))
    for thread in started:
        thread.start()
    deadline = time.monotonic() + 10
    while len(entered) < busy and time.monotonic() < deadline:
        time.sleep(0.001)
    assert len(entered) == busy
    assert threading.active_count() > busy + waiting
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
    [((10, 0), "10 busy workers", BUSY_BUDGET), ((0, 100), "100 waiting threads", WAITING_BUDGET)],
    indirect=["threads"],
)
def test_one_reading_of_the_stacks_is_within_its_budget(threads: int, name: str, budget: float) -> None:
    samples = StackSamples("ctx", lambda: None)
    result = paired(_per_reading(lambda: None), _per_reading(samples.tick), ROUNDS)
    attributed = sum(kept.samples for kept in samples.requests.values())
    assert attributed == threads * READINGS * ROUNDS  # every reading took the whole way: context and second look
    check_budget(f"resource profile, one reading, {name}", result, budget, "us", 1e-6)


def test_the_period_is_the_one_the_cost_was_measured_for() -> None:
    assert PERIOD_SECONDS == 0.05
