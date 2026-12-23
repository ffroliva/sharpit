"""SQL Trace retention: the reserve for failed and slow statements (BootUI) and the one for request statements."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

import pytest

from sharpit.engine.capture.sqlinsights import insights_report
from sharpit.engine.capture.sqltrace import ENTRY_KEYS, SqlTraceRecorder
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect


def _recorder(**options: Any) -> SqlTraceRecorder:
    return SqlTraceRecorder(Masker(Exposure.MASKED, True), **options)


def _record(recorder: SqlTraceRecorder, name: str, times: int = 1, *, millis: int = 1, **kw: Any) -> None:
    fields: dict[str, Any] = {"thread": "main", "connection_id": "c1", "dialect": Dialect.POSTGRESQL, **kw}
    for _ in range(times):
        recorder.record(f"select {name}", duration_ns=millis * 1_000_000, **fields)


def _names(recorder: SqlTraceRecorder) -> list[str]:
    return [entry["sql"].removeprefix("select ") for entry in recorder.report([])["entries"]]


def _ids(recorder: SqlTraceRecorder) -> list[int]:
    return [row["id"] for row in recorder.rows()]


def test_background_flood_keeps_the_latest_request_statements():
    recorder = _recorder()
    _record(recorder, "work", 3, request_id="r1")
    _record(recorder, "job", 1000)
    assert _names(recorder) == ["job"] * 197 + ["work"] * 3
    assert recorder.report([])["retention"]["reservedCapacity"] == 50


def test_a_slow_background_flood_keeps_the_latest_slow_statements_of_requests():
    recorder = _recorder()
    _record(recorder, "work", 3, millis=500, request_id="r1")
    _record(recorder, "job", 1000, millis=500)
    assert _names(recorder) == ["job"] * 197 + ["work"] * 3


def test_a_flood_after_the_request_keeps_the_latest_request_statements():
    recorder = _recorder()
    _record(recorder, "work", 3, request_id="r1")
    _record(recorder, "loop", 1000, request_id="r1", after_call=True)
    assert _names(recorder) == ["loop"] * 197 + ["work"] * 3


def test_a_failed_statement_after_the_request_is_still_kept():
    recorder = _recorder()
    _record(recorder, "loop_failed", success=False, request_id="r1", after_call=True)
    _record(recorder, "job", 1000)
    assert _names(recorder)[-1] == "loop_failed"


def test_an_entry_does_not_show_the_internal_mark_of_a_late_statement():
    recorder = _recorder()
    _record(recorder, "loop", request_id="r1", after_call=True)
    assert set(recorder.report([])["entries"][0]) == set(ENTRY_KEYS)


def test_a_failed_row_survives_a_flood_of_request_rows():
    recorder = _recorder()
    _record(recorder, "failed", success=False)
    _record(recorder, "work", 1000, request_id="r1")
    assert _names(recorder) == ["work"] * 199 + ["failed"]
    assert recorder.report([])["retention"]["reserved"] == 1


def test_a_flood_of_fast_statements_keeps_the_failed_and_slow_ones_up_to_the_reserve():
    # ported: SqlTraceRecorderTests.floodOfFastQueriesKeepsRecentFailedAndSlowExecutionsUpToTheReservedShare
    recorder = _recorder(max_entries=8, slow_query_threshold_millis=100, reserved_share_percent=50)
    _record(recorder, "failed_a", success=False)
    _record(recorder, "slow_a", millis=100)
    _record(recorder, "failed_b", success=False)
    _record(recorder, "slow_b", millis=250)
    _record(recorder, "failed_c", success=False)
    _record(recorder, "fast", 500, millis=99)
    assert _names(recorder) == ["fast"] * 4 + ["failed_c", "slow_b", "failed_b", "slow_a"]
    assert recorder.report([])["retention"] == {
        "applicationManaged": False,
        "capacity": 8,
        "reservedCapacity": 4,
        "retained": 8,
        "reserved": 4,
        "evicted": 497,
        "slowThresholdMillis": 100,
    }


def test_a_disabled_slow_threshold_reserves_only_failures():
    # ported: SqlTraceRecorderTests.disabledSlowThresholdReservesOnlyFailures
    recorder = _recorder(max_entries=4, slow_query_threshold_millis=0, reserved_share_percent=50)
    _record(recorder, "failed", success=False)
    _record(recorder, "very_slow", millis=60_000)
    _record(recorder, "fast", 10)
    assert _names(recorder) == ["fast"] * 3 + ["failed"]
    assert recorder.report([])["retention"]["reserved"] == 1
    assert recorder.report([])["retention"]["slowThresholdMillis"] == 0


def test_the_retention_reconciles_with_the_entries_the_stats_and_the_warning():
    # ported: SqlTraceRecorderTests.reportRetentionReconcilesWithEntriesStatsAndWarning (the request reserve is named)
    recorder = _recorder(max_entries=4, reserved_share_percent=25)
    _record(recorder, "failed", success=False)
    _record(recorder, "fast", 6)
    report = recorder.report([])
    assert len(report["entries"]) == 4
    assert report["retention"]["retained"] == 4
    assert report["stats"]["evicted"] == 3
    assert report["retention"]["evicted"] == 3
    assert report["retention"]["reserved"] == 1
    assert report["stats"]["failedQueries"] == 1
    assert report["warnings"] == [
        "Older queries were dropped; the buffer keeps up to 4 executions, reserving 1 for the most recent failed or "
        "slow ones and 1 for the most recent ones run in an HTTP request before its ASGI call returned, so routine "
        "executions are dropped first. The counts and the average cover the executions left, so those kept longer "
        "weigh more in them than in the traffic."
    ]


def test_a_zero_share_keeps_strictly_the_newest():
    # ported: SqlTraceRecorderTests.zeroReservedShareKeepsTheStrictlyNewestWarning
    recorder = _recorder(max_entries=2, reserved_share_percent=0)
    _record(recorder, "failed", success=False)
    _record(recorder, "work", request_id="r1")
    _record(recorder, "fast_a")
    _record(recorder, "fast_b")
    report = recorder.report([])
    assert _names(recorder) == ["fast_b", "fast_a"]
    assert report["retention"]["reservedCapacity"] == 0
    assert report["warnings"] == ["Older queries were dropped; the buffer keeps up to 2 executions, newest first."]


def test_rows_stay_oldest_first_by_id_across_the_reserves():
    recorder = _recorder(max_entries=8)
    _record(recorder, "work", request_id="r1")
    _record(recorder, "failed", success=False)
    _record(recorder, "work", request_id="r2")
    _record(recorder, "job", 20)
    assert _ids(recorder) == [1, 2, 3, 19, 20, 21, 22, 23]


def test_clear_empties_the_reserves_and_keeps_the_eviction_count():
    recorder = _recorder(max_entries=4)
    _record(recorder, "failed", success=False)
    _record(recorder, "job", 5)
    recorder.clear()
    retention = recorder.report([])["retention"]
    assert recorder.rows() == []
    assert (retention["reservedCapacity"], retention["reserved"], retention["evicted"]) == (1, 0, 2)


def test_a_count_over_evicted_rows_is_unknown():
    """The reserve holds an old row in the place of one recorded since the checkout: the rows left would undercount."""
    recorder = _recorder(max_entries=8)
    _record(recorder, "work", 2, request_id="r1", connection_id="c0")
    start = recorder.checkout_cursor()
    _record(recorder, "job", 7)
    assert _ids(recorder) == [1, 2, 4, 5, 6, 7, 8, 9]
    assert recorder.count_for_connection("c1", start) is None


def test_a_count_stays_exact_while_the_reserve_holds_older_rows():
    recorder = _recorder(max_entries=8)
    _record(recorder, "work", 2, request_id="r1")
    _record(recorder, "job", 20)
    start = recorder.checkout_cursor()
    _record(recorder, "job", 2)
    _record(recorder, "other", connection_id="c2")
    assert _ids(recorder)[:2] == [1, 2]
    assert recorder.count_for_connection("c1", start) == 2


class _VisitCounter(dict[int, dict[str, Any]]):
    """The rows of a buffer, counting each one a reader takes."""

    visited = 0

    def values(self) -> Any:
        return _CountedValues(self, list(super().values()))

    def count(self, rows: Iterable[Any]) -> Iterator[Any]:
        for row in rows:
            self.visited += 1
            yield row


class _CountedValues:
    def __init__(self, owner: _VisitCounter, rows: list[Any]) -> None:
        self._owner, self._rows = owner, rows

    def __iter__(self) -> Iterator[Any]:
        return self._owner.count(self._rows)

    def __reversed__(self) -> Iterator[Any]:
        return self._owner.count(reversed(self._rows))


def test_a_connection_release_visits_only_the_rows_recorded_since_the_checkout():
    recorder = _recorder(max_entries=1000)
    _record(recorder, "job", 1000)
    start = recorder.checkout_cursor()
    _record(recorder, "job", 2)
    rows = recorder._entries._rows = _VisitCounter(recorder._entries._rows)
    assert recorder.count_for_connection("c1", start) == 2
    assert rows.visited == 2


def test_a_connection_release_visits_a_bounded_number_of_rows():
    recorder = _recorder(max_entries=5000)
    _record(recorder, "job", 5000)
    rows = recorder._entries._rows = _VisitCounter(recorder._entries._rows)
    recorder.count_for_connection("c1", 0)
    assert rows.visited <= 1000


@pytest.mark.parametrize(("statements", "counted"), [(1000, 1000), (1001, None)])
def test_a_count_over_more_rows_than_the_bound_is_unknown(statements: int, counted: int | None):
    recorder = _recorder(max_entries=2000)
    _record(recorder, "job", statements)
    assert recorder.count_for_connection("c1", 0) == counted


def test_insights_say_that_reserved_statements_are_over_represented():
    # derived: SqlTraceInsightsService adds this note when executions were evicted and a share is reserved
    recorder = _recorder(max_entries=4)
    _record(recorder, "job", 5)
    notes = insights_report(recorder, None, None)["notes"]
    assert [note for note in notes if "over-represent" in note] == [
        "Failed and slow executions, and those run in an HTTP request before its ASGI call returned, are kept longer "
        "than routine ones (up to 1 and 1 of the buffer), so the window can over-represent them relative to the "
        "traffic that produced them, and an older one can land in Unattributed once the request that issued it "
        "has aged out."
    ]


def test_insights_without_a_reserve_or_an_eviction_say_nothing_of_one():
    full, roomy = _recorder(max_entries=4, reserved_share_percent=0), _recorder()
    for recorder in (full, roomy):
        _record(recorder, "job", 5)
    notes = insights_report(full, None, None)["notes"] + insights_report(roomy, None, None)["notes"]
    assert [note for note in notes if "over-represent" in note] == []
