"""What making room costs a Side Effects read: 10,000 new unconfirmed matches drained into a store at its caps.

The drain runs under the service's lock. Off is the same drain into a store that never fills. How to read a failure:
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import time

from tests.overhead import check_budget, paired

from sharpit.engine.collectors.sideeffects.store import MAX_ROWS, SideEffectsStore

DRAINED = 10_000  # the ring's capacity
MAKE_ROOM_BUDGET = 5.0e-6  # a row: 50 ms for the drain, the ceiling of the Live Activity read


class _Rings:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def drain(self, sensor: str) -> list[dict[str, object]]:
        if sensor != "security-sinks":
            return []
        drained, self.rows = self.rows, []
        return drained

    def cleared_at(self, sensor: str) -> int:
        del sensor
        return 0


def _match(index: int) -> dict[str, object]:
    return {
        "source": "security-sinks",
        "kind": "command",
        "target": f"convert, argument {index}",
        "parameter": "name",
        "numeric": True,
        "callSite": "app:run",
        "at": index + 1,
        "requestId": f"{index:016x}",
        "rawHash": index + 1,
        "redactedHash": 2,
    }


def _drain(cap: int) -> float:
    rings = _Rings()
    store = SideEffectsStore(rings, max_rows_per_sensor=cap, max_rows=cap)
    rings.rows = [_match(index) for index in range(MAX_ROWS)]
    store.drain()
    rings.rows = [_match(index) for index in range(MAX_ROWS, MAX_ROWS + DRAINED)]
    started = time.perf_counter()
    store.drain()
    elapsed = time.perf_counter() - started
    assert store.unconfirmed() == MAX_ROWS + DRAINED
    return elapsed / DRAINED


def test_full_drain_at_the_cap_is_bounded() -> None:
    # adapted from: SideEffectsStore.evictUnconfirmed (:1243-1260), which reads every row for each new one
    result = paired(off=lambda: _drain(2 * DRAINED), on=lambda: _drain(MAX_ROWS), rounds=6)
    check_budget("side effects, a new match at the cap", result, MAKE_ROOM_BUDGET, "us", 1e-6)
