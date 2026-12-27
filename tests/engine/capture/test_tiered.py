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
    """The rule stated directly: the first reserve holds the newest flagged rows, the second the newest request rows
    the first does not hold; over capacity, the oldest row that neither holds goes."""

    def __init__(self, capacity: int, share: int) -> None:
        self.capacity = capacity
        self.reserve = reserved_capacity(capacity, share)
        self.request_reserve = min(self.reserve, capacity - 1 - self.reserve)
        self.rows: list[tuple[int, bool, bool]] = []

    def add(self, value: int, flagged: bool, request: bool) -> None:
        self.rows.append((value, flagged, request))
        if len(self.rows) > self.capacity:
            self.rows.remove(self._oldest_unheld())

    def _oldest_unheld(self) -> tuple[int, bool, bool]:
        first, second = self.reserve, self.request_reserve
        oldest = self.rows[-1]
        for row in reversed(self.rows):
            if row[1] and first:
                first -= 1
            elif row[2] and second:
                second -= 1
            else:
                oldest = row
        return oldest


def _check_against_the_model(rng: random.Random, capacity: int, share: int, steps: int, request_rate: float) -> None:
    buffer, model, failure_rate = TieredBuffer[int](capacity, share), _ReferenceModel(capacity, share), rng.random()
    for value in range(steps):
        flagged, request = rng.random() < failure_rate, rng.random() < request_rate
        buffer.add(value, flagged, request)
        model.add(value, flagged, request)
        rows, retention = buffer.oldest_first(), buffer.retention(0)
        assert rows == [row[0] for row in model.rows], f"capacity {capacity}, share {share}, after {value}"
        assert rows[-1] == value
        assert retention["reserved"] <= retention["reservedCapacity"]
        assert retention["retained"] + retention["evicted"] == value + 1


@pytest.mark.parametrize("request_rate", [0.0, 0.5], ids=["two-tiers", "with-request-rows"])
def test_the_buffer_matches_the_reference_model_under_random_load(request_rate: float):
    # ported: TieredCaptureBufferTests.matchesTheReferenceEvictionModelUnderRandomMixedLoad (first case)
    rng = random.Random(42)
    for _ in range(200):
        _check_against_the_model(rng, rng.randint(1, 12), rng.randrange(110), 80, request_rate)


@pytest.mark.parametrize("share", [0, 25, 50, 75, 100])
@pytest.mark.parametrize("capacity", [1, 2, 3, 10, 200])
def test_the_buffer_matches_the_reference_model_at_each_capacity_and_share(capacity: int, share: int):
    rng = random.Random(f"{capacity}/{share}")
    for request_rate in (0.1, 0.5, 0.9):
        _check_against_the_model(rng, capacity, share, 2 * capacity + 60, request_rate)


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
    assert max(map(len, seen)) <= 50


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


def test_a_flagged_request_row_outside_the_first_reserve_is_kept_as_a_request_row():
    buffer = TieredBuffer[str](8, 25)
    for i in range(3):
        buffer.add(f"slow-request-{i}", True, request=True)
    for i in range(1000):
        buffer.add(f"slow-job-{i}", True)
    assert buffer.oldest_first() == [
        *("slow-request-1", "slow-request-2"),
        *(f"slow-job-{i}" for i in range(994, 1000)),
    ]


def test_a_flagged_request_row_enters_the_second_reserve_by_its_age():
    buffer = TieredBuffer[str](6, 25)  # one row in each reserve
    buffer.add("slow-request", True, request=True)
    buffer.add("request", False, request=True)
    for i in range(6):
        buffer.add(f"slow-job-{i}", True)
    assert buffer.oldest_first() == ["request", *(f"slow-job-{i}" for i in range(1, 6))]


class _SizeWatch(dict[int, str]):
    """The rows of a buffer, with the largest size a reader without a lock could have seen."""

    largest = 0

    def __setitem__(self, key: int, value: str) -> None:
        super().__setitem__(key, value)
        self.largest = max(self.largest, len(self))


def test_no_reader_sees_more_rows_than_the_capacity():
    buffer = TieredBuffer[str](3, 25)
    rows = buffer._rows = _SizeWatch()
    _fill(buffer, *((f"r{i}", False) for i in range(10)))
    assert rows.largest == 3


@pytest.mark.parametrize(("share", "expected"), [(25, (2, 2)), (50, (5, 4)), (100, (9, 0)), (0, (0, 0))])
def test_the_two_reserves_leave_a_slot_for_the_newest_row(share: int, expected: tuple[int, int]):
    buffer = TieredBuffer[str](10, share)
    reserves = (buffer.reserved_capacity, buffer.request_reserved_capacity)
    assert reserves == expected
