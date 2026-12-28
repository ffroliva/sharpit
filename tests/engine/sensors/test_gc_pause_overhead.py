"""What the garbage-collection callback adds to a collection, and its charge to the end of a request."""

from __future__ import annotations

import gc
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from tests.overhead import check_budget, paired

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors import gc_pauses
from sharpit.engine.sensors.gc_pauses import CAPACITY, GcPauses

US = 1e-6
COLLECTION_BUDGET = 3 * US  # both calls of one collection, short or recorded
REQUEST_BUDGET = 4 * US  # a request's end without a new pause
FULL_REQUEST_BUDGET = 500 * US  # the end of a request that ran through every pause the ring holds
ROUNDS, TIMES = 201, 500


@pytest.fixture
def pauses() -> Iterator[GcPauses]:
    enabled = gc.isenabled()
    gc.disable()  # a real collection would be timed as a call
    armed = GcPauses()
    assert armed.attach() is not None
    yield armed
    armed.detach()
    if enabled:
        gc.enable()


def _timed(call: Callable[[], object], times: int = TIMES) -> Callable[[], float]:
    def _round() -> float:
        started = time.perf_counter()
        for _ in range(times):
            call()
        return (time.perf_counter() - started) / times

    return _round


def _nothing(phase: str, info: dict[str, int]) -> None:
    del phase, info


def _collection(callback: Callable[[str, dict[str, int]], None]) -> Callable[[], None]:
    info = {"generation": 0, "collected": 0, "uncollectable": 0}

    def _run() -> None:
        callback("start", info)
        callback("stop", info)

    return _run


@pytest.mark.parametrize(("threshold", "counter"), [(10**12, "_shorter"), (0, "_recorded")], ids=["short", "recorded"])
def test_a_collection_costs_little(
    pauses: GcPauses, monkeypatch: pytest.MonkeyPatch, threshold: int, counter: str
) -> None:
    assert pauses.measuring()
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", threshold)
    before = getattr(gc_pauses, counter)
    result = paired(_timed(_collection(_nothing)), _timed(_collection(gc_pauses._on_collection)), ROUNDS)
    assert getattr(gc_pauses, counter) == before + ROUNDS * TIMES
    check_budget(f"gc callback {counter}", result, COLLECTION_BUDGET, "us", US)


def _event() -> dict[str, Any]:
    return {"startNanos": time.perf_counter_ns(), "durationNanos": 1}


def test_the_end_of_a_request_without_a_pause_costs_little(pauses: GcPauses) -> None:
    journal = RuntimeJournal(sources=("gc", "http"))
    last: list[dict[str, Any]] = [{}]

    def _on() -> None:
        event = last[0] = _event()
        pauses.charge(event)
        pauses.publish(journal)

    result = paired(_timed(_event), _timed(_on), ROUNDS)
    assert last[0]["gcPauses"] == 0
    check_budget("gc pauses, request end", result, REQUEST_BUDGET, "us", US)


def test_the_end_of_a_request_with_every_pause_kept_costs_little(
    pauses: GcPauses, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", 0)
    start = time.perf_counter_ns()
    for _ in range(CAPACITY):
        _collection(gc_pauses._on_collection)()
    event: dict[str, Any] = {"startNanos": start, "durationNanos": time.perf_counter_ns() - start}
    result = paired(_timed(lambda: dict(event), 20), _timed(lambda: pauses.charge(dict(event)), 20), ROUNDS)
    pauses.charge(event)
    assert event["gcPauses"] == CAPACITY
    check_budget("gc pauses, request end with a full ring", result, FULL_REQUEST_BUDGET, "us", US)
