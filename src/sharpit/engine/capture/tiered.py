"""Stub: keeps the first rows and reserves nothing."""

from __future__ import annotations

from typing import Any


def reserved_capacity(capacity: int, reserved_share_percent: int) -> int:
    del capacity, reserved_share_percent
    return -1


class TieredBuffer[T]:
    def __init__(self, capacity: int, reserved_share_percent: int) -> None:
        self.capacity = capacity
        self.reserved_capacity = reserved_capacity(capacity, reserved_share_percent)
        self.request_reserved_capacity = -1
        self.evicted = -1
        self._rows: list[T] = []

    def add(self, row: T, flagged: bool, request: bool = False) -> None:
        del flagged, request
        if len(self._rows) < self.capacity:
            self._rows.append(row)

    def clear(self) -> None:
        """Stub: clears nothing."""

    def oldest_first(self) -> list[T]:
        return list(self._rows)

    def retention(self, slow_threshold_millis: int) -> dict[str, Any]:
        del slow_threshold_millis
        keys = ("capacity", "reservedCapacity", "retained", "reserved", "evicted", "slowThresholdMillis")
        return {"applicationManaged": True, **dict.fromkeys(keys, -1)}
