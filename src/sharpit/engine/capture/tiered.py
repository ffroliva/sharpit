"""Port of BootUI ``TieredCaptureBuffer``: a bounded buffer that keeps failure evidence longer than routine evidence.

A share of the capacity is reserved for the newest rows flagged as failed or slow. When the buffer is full, the oldest
row outside a reserve is evicted, so a flood of routine rows cannot evict the reserved ones.

Two changes from BootUI: request rows have a second reserve of the same share, which also takes the flagged request rows
the first one lets go, and the rows live in one dict in insertion order, so ``oldest_first`` is one atomic copy.
"""

from __future__ import annotations

from collections import deque
from heapq import heappop, heappush, heappushpop
from itertools import islice
from typing import Any


def reserved_capacity(capacity: int, reserved_share_percent: int) -> int:
    """The share, rounded down and never the whole buffer: the newest row always has a slot."""
    capacity = max(1, capacity)
    return min(capacity * max(0, reserved_share_percent) // 100, capacity - 1)


class TieredBuffer[T]:
    """The caller serialises ``add`` and ``clear``; a read takes no lock."""

    def __init__(self, capacity: int, reserved_share_percent: int) -> None:
        self.capacity = max(1, capacity)
        self.reserved_capacity = reserved_capacity(capacity, reserved_share_percent)
        # what the first reserve leaves, less the slot of the newest row
        self.request_reserved_capacity = min(self.reserved_capacity, self.capacity - 1 - self.reserved_capacity)
        self.evicted = 0
        self._sequence = 0
        self._rows: dict[int, T] = {}
        self._flagged: deque[tuple[int, bool]] = deque()  # the first reserve: key, and whether it is a request row
        self._request: list[int] = []  # the second reserve, a heap: a row the first one lets go can be older
        self._released: list[int] = []  # a heap: the rows both reserves let go
        self._routine: deque[int] = deque()

    def add(self, row: T, flagged: bool, request: bool = False) -> None:
        """Keep ``row``; ``flagged`` is failed or slow. A full reserve passes its oldest row on to the next tier."""
        self._sequence = key = self._sequence + 1
        rows, released, routine = self._rows, self._released, self._routine
        if flagged:
            self._reserve_flagged(key, request)
        elif request and len(self._request) >= self.request_reserved_capacity:  # the usual case, inline
            heappush(released, heappushpop(self._request, key))
        elif request:
            heappush(self._request, key)
        else:
            routine.append(key)
        if len(rows) >= self.capacity:  # before the store: a reader never sees more than the capacity
            # the oldest key outside a reserve; never the new row's, as the reserves hold at most capacity - 1
            of_released = released and (not routine or released[0] < routine[0])
            del rows[heappop(released) if of_released else routine.popleft()]
            self.evicted += 1
        rows[key] = row

    def _reserve_flagged(self, key: int, request: bool) -> None:
        self._flagged.append((key, request))
        if len(self._flagged) <= self.reserved_capacity:
            return
        key, request = self._flagged.popleft()
        if request:
            heappush(self._request, key)
            if len(self._request) <= self.request_reserved_capacity:
                return
            key = heappop(self._request)
        heappush(self._released, key)

    def clear(self) -> None:
        """Drop every row; ``evicted`` stays, it counts the rows lost to the capacity since startup."""
        self._rows.clear()
        self._flagged.clear()
        self._request.clear()
        self._released.clear()
        self._routine.clear()

    def oldest_first(self) -> list[T]:
        # shortcut: atomic only under the GIL; a free-threaded build needs a retry on the dict's RuntimeError.
        return list(self._rows.values())

    def newest_first(self, limit: int) -> list[T]:
        """The newest ``limit`` rows; takes only those, whatever the capacity."""
        return list(islice(reversed(self._rows.values()), limit))

    def retention(self, slow_threshold_millis: int) -> dict[str, Any]:
        """``CaptureRetentionDto``; the reserved counts are BootUI's, the failed and slow rows only."""
        return {
            "applicationManaged": False,
            "capacity": self.capacity,
            "reservedCapacity": self.reserved_capacity,
            "retained": len(self._rows),
            "reserved": len(self._flagged),
            "evicted": self.evicted,
            "slowThresholdMillis": max(0, slow_threshold_millis),
        }
