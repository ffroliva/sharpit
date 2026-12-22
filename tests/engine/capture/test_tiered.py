"""``TieredBuffer``: BootUI ``TieredCaptureBufferTests`` case by case, then the second reserve for request rows.

BootUI's ``newestFirst()`` is read here as ``oldest_first()`` reversed. The null record of
``clearDropsRecordsButKeepsTheEvictionCount`` is left out: a row is never ``None``.
"""

from __future__ import annotations

import random
import threading
from typing import Any

import pytest

from sharpit.engine.capture.sqltrace import SqlTraceRecorder
from sharpit.engine.capture.tiered import TieredBuffer, reserved_capacity
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect


def _newest(buffer: TieredBuffer[Any]) -> list[Any]:
    return buffer.oldest_first()[::-1]


def _fill(buffer: TieredBuffer[str], *rows: tuple[str, bool]) -> None:
    for row, flagged in rows:
        buffer.add(row, flagged)


@pytest.mark.parametrize(
    ("capacity", "share", "expected"),
    [
        (200, 25, 50),
        (10, 25, 2),
        (3, 25, 0),
        (10, 0, 0),
        (10, -5, 0),
        (10, 100, 9),
        (10, 250, 9),
        (1, 100, 0),
        (0, 50, 0),
        (2**31 - 1, 100, 2**31 - 2),
    ],
)
def test_the_share_is_rounded_down_and_never_the_whole_buffer(capacity: int, share: int, expected: int):
    # ported: TieredCaptureBufferTests.reservesTheConfiguredShareRoundedDownAndNeverTheWholeBuffer
    assert reserved_capacity(capacity, share) == expected


def test_a_flood_of_routine_rows_keeps_the_latest_failures_up_to_the_reserve():
    # ported: TieredCaptureBufferTests.floodOfRoutineRecordsKeepsTheMostRecentFailuresUpToTheReservedCapacity
    buffer = TieredBuffer[str](10, 30)
    _fill(buffer, *((f"failure-{i}", True) for i in range(1, 6)))
    _fill(buffer, *((f"ok-{i}", False) for i in range(1, 1001)))
    ok = [f"ok-{i}" for i in range(1000, 993, -1)]
    assert _newest(buffer) == [*ok, "failure-5", "failure-4", "failure-3"]
    assert buffer.retention(0)["reserved"] == 3
    assert buffer.evicted == 1_005 - 10


def test_rows_stay_in_order_across_the_tiers():
    # ported: TieredCaptureBufferTests.readsStayNewestFirstAcrossBothTiers
    buffer = TieredBuffer[str](6, 50)
    _fill(buffer, ("a", False), ("b", True), ("c", False), ("d", True), ("e", False))
    assert buffer.oldest_first() == ["a", "b", "c", "d", "e"]
    _fill(buffer, ("f", False), ("g", False))
    assert _newest(buffer) == ["g", "f", "e", "d", "c", "b"]
    _fill(buffer, ("h", False))  # "c" goes before the older "b", which the reserve holds
    assert _newest(buffer) == ["h", "g", "f", "e", "d", "b"]


def test_a_full_reserve_evicts_its_own_oldest_row_by_age():
    # ported: TieredCaptureBufferTests.fullReservedShareEvictsItsOwnOldestRecordByAge
    buffer = TieredBuffer[str](4, 50)
    _fill(buffer, ("f1", True), ("f2", True), ("ok1", False), ("f3", True), ("ok2", False))
    assert _newest(buffer) == ["ok2", "f3", "ok1", "f2"]  # f1 was outside the reserve and the oldest row
    _fill(buffer, ("f4", True))
    assert _newest(buffer) == ["f4", "ok2", "f3", "ok1"]
    _fill(buffer, ("ok3", False))
    assert _newest(buffer) == ["ok3", "f4", "ok2", "f3"]
    assert buffer.retention(0)["reserved"] == 2


def test_failures_alone_fill_the_whole_capacity():
    # ported: TieredCaptureBufferTests.failureOnlyTrafficStillFillsTheWholeCapacity
    buffer = TieredBuffer[str](5, 20)
    _fill(buffer, *((f"failure-{i}", True) for i in range(1, 9)))
    assert _newest(buffer) == [f"failure-{i}" for i in (8, 7, 6, 5, 4)]
    assert buffer.retention(0)["reserved"] == 1
    assert buffer.evicted == 3


def test_a_capacity_of_one_keeps_the_newest_row():
    # ported: TieredCaptureBufferTests.capacityOfOneAlwaysKeepsTheNewestRecord
    buffer = TieredBuffer[str](1, 100)
    _fill(buffer, ("failure", True), ("ok", False))
    assert _newest(buffer) == ["ok"]
    _fill(buffer, ("another-failure", True))
    assert _newest(buffer) == ["another-failure"]
    assert buffer.reserved_capacity == 0
    assert buffer.retention(0)["reserved"] == 0
    assert buffer.evicted == 2


def test_a_zero_share_evicts_strictly_oldest_first():
    # ported: TieredCaptureBufferTests.zeroShareEvictsStrictlyOldestFirst
    buffer = TieredBuffer[str](3, 0)
    _fill(buffer, ("failure", True), ("ok1", False), ("ok2", False), ("ok3", False))
    assert _newest(buffer) == ["ok3", "ok2", "ok1"]
    assert buffer.retention(0)["reserved"] == 0


def test_the_newest_row_stays_when_the_reserve_is_almost_the_whole_buffer():
    # ported: TieredCaptureBufferTests.newestRecordIsAlwaysRetainedWhenTheReservationIsAlmostTheWholeBuffer
    buffer = TieredBuffer[str](3, 100)
    _fill(buffer, ("f1", True), ("f2", True), ("ok1", False), ("ok2", False))
    assert _newest(buffer) == ["ok2", "f2", "f1"]


def test_clear_drops_the_rows_and_keeps_the_eviction_count():
    # ported: TieredCaptureBufferTests.clearDropsRecordsButKeepsTheEvictionCount
    buffer = TieredBuffer[str](2, 50)
    _fill(buffer, ("a", False), ("b", True), ("c", False))
    buffer.clear()
    assert buffer.oldest_first() == []
    assert buffer.retention(250) == {
        "applicationManaged": False,
        "capacity": 2,
        "reservedCapacity": 1,
        "retained": 0,
        "reserved": 0,
        "evicted": 1,
        "slowThresholdMillis": 250,
    }


def test_a_cleared_buffer_reserves_again():
    buffer = TieredBuffer[str](4, 25)
    _fill(buffer, ("old", True))
    buffer.clear()
    _fill(buffer, ("failure", True), *((f"ok-{i}", False) for i in range(10)))
    assert buffer.oldest_first() == ["failure", "ok-7", "ok-8", "ok-9"]


def test_the_retention_counts_reconcile_with_the_rows():
    # ported: TieredCaptureBufferTests.retentionCountsReconcileWithTheRetainedRecords
    buffer = TieredBuffer[str](8, 25)
    _fill(buffer, *((f"r{i}", i % 4 == 0) for i in range(30)))
    assert buffer.retention(-1) == {
        "applicationManaged": False,
        "capacity": 8,
        "reservedCapacity": 2,
        "retained": 8,
        "reserved": 2,
        "evicted": 22,
        "slowThresholdMillis": 0,
    }
    assert len(buffer.oldest_first()) == 8


class _ReferenceModel:
    """The rule stated directly: over capacity, evict the oldest row that is not one of the newest of its reserve."""

    def __init__(self, capacity: int, reserves: dict[str, int]) -> None:
        self.capacity, self.reserves = capacity, reserves
        self.rows: list[tuple[int, str]] = []

    def add(self, row: int, tier: str) -> None:
        self.rows.append((row, tier))
        if len(self.rows) > self.capacity:
            self.rows.remove(next(r for r in self.rows if not self._held(r)))

    def _held(self, row: tuple[int, str]) -> bool:
        newer = sum(tier == row[1] for value, tier in self.rows if value > row[0])
        return newer < self.reserves.get(row[1], 0)


@pytest.mark.parametrize("request_rate", [0.0, 0.5], ids=["two-tiers", "with-request-rows"])
def test_the_buffer_matches_the_reference_model_under_random_load(request_rate: float):
    # ported: TieredCaptureBufferTests.matchesTheReferenceEvictionModelUnderRandomMixedLoad (first case)
    rng = random.Random(42)
    for _ in range(200):
        capacity, share, failure_rate = rng.randint(1, 12), rng.randrange(110), rng.random()
        buffer = TieredBuffer[int](capacity, share)
        reserve = reserved_capacity(capacity, share)
        request_reserve = min(reserve, capacity - 1 - reserve)
        model = _ReferenceModel(capacity, {"flagged": reserve, "request": request_reserve})
        for value in range(80):
            flagged, request = rng.random() < failure_rate, rng.random() < request_rate
            buffer.add(value, flagged, request)
            model.add(value, "flagged" if flagged else "request" if request else "routine")
            rows, retention = buffer.oldest_first(), buffer.retention(0)
            assert rows == [row for row, _ in model.rows], f"capacity {capacity}, share {share}, after {value}"
            assert rows[-1] == value
            assert retention["reserved"] <= retention["reservedCapacity"]
            assert retention["retained"] + retention["evicted"] == value + 1


def test_concurrent_writers_never_exceed_the_capacity():
    # ported: TieredCaptureBufferTests.concurrentWritersNeverExceedCapacityAndCountsReconcile
    # The recorder's lock serialises the writers, so the case runs through it; its readers take no lock.
    recorder = SqlTraceRecorder(Masker(Exposure.MASKED, True), max_entries=50, reserved_share_percent=25)
    threads, per_thread = 8, 250
    start = threading.Barrier(threads)
    seen: list[list[int]] = []

    def write() -> None:
        start.wait()
        for i in range(per_thread):
            recorder.record(
                "select 1", duration_ns=1, thread="t", connection_id=None, dialect=Dialect.SQLITE, success=i % 7 != 0
            )
            if i % 10 == 0:
                seen.append([row["id"] for row in recorder.rows()])

    writers = [threading.Thread(target=write) for _ in range(threads)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(30)
    retention = recorder.report([])["retention"]
    assert (retention["retained"], retention["reserved"]) == (50, 12)
    assert retention["evicted"] == threads * per_thread - 50
    assert len(seen) == threads * per_thread // 10
    assert [ids for ids in seen if ids != sorted(set(ids))] == []
    assert max(map(len, seen)) <= 51  # a lock-free read may fall between a store and its eviction


# --- the second reserve, for request rows (sharpit only) --------------------------------------------------------------


def test_a_failure_survives_a_flood_of_request_rows():
    buffer = TieredBuffer[str](8, 25)
    buffer.add("failure", True, request=True)
    for i in range(1000):
        buffer.add(f"request-{i}", False, request=True)
    assert buffer.oldest_first() == ["failure", *(f"request-{i}" for i in range(993, 1000))]


def test_request_rows_survive_a_flood_of_failures():
    buffer = TieredBuffer[str](8, 25)
    buffer.add("request", False, request=True)
    for i in range(1000):
        buffer.add(f"failure-{i}", True)
    assert buffer.oldest_first() == ["request", *(f"failure-{i}" for i in range(993, 1000))]


@pytest.mark.parametrize(("share", "expected"), [(25, (2, 2)), (50, (5, 4)), (100, (9, 0)), (0, (0, 0))])
def test_the_two_reserves_leave_a_slot_for_the_newest_row(share: int, expected: tuple[int, int]):
    buffer = TieredBuffer[str](10, share)
    assert (buffer.reserved_capacity, buffer.request_reserved_capacity) == expected
