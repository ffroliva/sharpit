"""Port of BootUI ``TieredCaptureBuffer``: a bounded buffer that keeps failure evidence longer than routine evidence.

A share of the capacity is reserved for the newest rows flagged as failed or slow. When the buffer is full, the oldest
row outside a reserve is evicted, so a flood of routine rows cannot evict the reserved ones.

Two changes from BootUI: rows of a request have a second reserve of the same share, and the rows live in one dict in
insertion order, with a queue of keys per tier, so ``oldest_first`` is one atomic copy.
"""

from __future__ import annotations

from collections import deque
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
        self._routine: deque[int] = deque()
        self._request: deque[int] = deque()
        self._flagged: deque[int] = deque()

    def add(self, row: T, flagged: bool, request: bool = False) -> None:
        """Keep ``row``; ``flagged`` (failed or slow) wins over ``request`` when both hold."""
        self._sequence += 1
        self._rows[self._sequence] = row
        tier = self._flagged if flagged else self._request if request else self._routine
        tier.append(self._sequence)
        if len(self._rows) > self.capacity:
            del self._rows[self._oldest_unreserved().popleft()]
            self.evicted += 1

    def _oldest_unreserved(self) -> deque[int]:
        """The queue that starts with the oldest row outside a reserve; the reserves never fill the buffer."""
        oldest = self._routine
        if len(self._request) > self.request_reserved_capacity and (not oldest or self._request[0] < oldest[0]):
            oldest = self._request
        if len(self._flagged) > self.reserved_capacity and (not oldest or self._flagged[0] < oldest[0]):
            oldest = self._flagged
        return oldest

    def clear(self) -> None:
        """Drop every row; ``evicted`` stays, it counts the rows lost to the capacity since startup."""
        self._rows.clear()
        self._routine.clear()
        self._request.clear()
        self._flagged.clear()

    def oldest_first(self) -> list[T]:
        # shortcut: atomic only under the GIL; a free-threaded build needs a retry on the dict's RuntimeError.
        return list(self._rows.values())

    def retention(self, slow_threshold_millis: int) -> dict[str, Any]:
        """``CaptureRetentionDto``; the reserved counts are BootUI's, the failed and slow rows only."""
        return {
            "applicationManaged": False,
            "capacity": self.capacity,
            "reservedCapacity": self.reserved_capacity,
            "retained": len(self._rows),
            "reserved": min(len(self._flagged), self.reserved_capacity),
            "evicted": self.evicted,
            "slowThresholdMillis": max(0, slow_threshold_millis),
        }
