"""# derived: a collection on the recording thread can run a finalizer that runs SQL: the recorder must not hang it."""

from __future__ import annotations

import gc
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import pytest

from sharpit.engine.capture import sqltrace
from sharpit.engine.capture.sqltrace import MAX_AGGREGATES, SqlTraceRecorder
from sharpit.engine.capture.tiered import TieredBuffer
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect

WAIT_SECONDS = 2.0


def _recorder(**options: Any) -> SqlTraceRecorder:
    masker = Masker(Exposure.MASKED, True)
    masker.identity_key = b"k" * 32
    return SqlTraceRecorder(masker, **options)


def _record(recorder: SqlTraceRecorder, sql: str = "select 1") -> None:
    recorder.record(sql, duration_ns=1_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE)


def _collect(action: Callable[[], object]) -> None:
    """A real collection whose finalizer runs ``action``, as one between two bytecodes does."""

    class Finalized:
        def __del__(self) -> None:
            action()

    garbage = Finalized()
    garbage.cycle = garbage  # pyright: ignore[reportAttributeAccessIssue]
    del garbage
    gc.collect()


def _finishes(action: Callable[[], object]) -> bool:
    finished = threading.Event()

    def run() -> None:
        action()
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    return finished.wait(WAIT_SECONDS)


def test_a_finalizer_that_runs_sql_during_a_record_does_not_deadlock():
    recorder = _recorder()

    class Collected(TieredBuffer[Any]):
        collecting = True

        def add(self, row: Any, flagged: bool, request: bool = False) -> None:
            super().add(row, flagged, request)
            if self.collecting:
                self.collecting = False
                _collect(lambda: _record(recorder, "select 2"))

    recorder._entries = Collected(recorder.max_entries, 25)  # pyright: ignore[reportPrivateUsage]

    assert _finishes(lambda: _record(recorder))


def test_both_statements_of_a_reentered_record_are_counted():
    recorder = _recorder()

    class Collected(TieredBuffer[Any]):
        collecting = True

        def add(self, row: Any, flagged: bool, request: bool = False) -> None:
            super().add(row, flagged, request)
            if self.collecting:
                self.collecting = False
                _collect(lambda: _record(recorder, "select 2"))

    recorder._entries = Collected(recorder.max_entries, 25)  # pyright: ignore[reportPrivateUsage]

    assert _finishes(lambda: _record(recorder))
    assert recorder.totals().statements == 2


def test_a_failed_record_leaves_no_queued_clear_for_the_next_statement():
    """A store that raises after a same-thread ``clear`` was queued must not clear the next, unrelated statement."""
    recorder = _recorder()

    class Failing(TieredBuffer[Any]):
        failing = True

        def add(self, row: Any, flagged: bool, request: bool = False) -> None:
            if self.failing:
                self.failing = False
                _collect(recorder.clear)  # queued: the store is in progress
                raise RuntimeError("store failed")
            super().add(row, flagged, request)

    recorder._entries = Failing(recorder.max_entries, 25)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="store failed"):
        _record(recorder, "select 1")

    _record(recorder, "select 2")
    assert len(recorder.rows()) == 1


def test_a_finalizer_that_clears_while_rows_are_counted_does_not_break_the_count():
    """The count reads a copy of the rows, so a same-thread ``clear`` under way changes nothing in it."""
    recorder = _recorder()

    class Collected(TieredBuffer[Any]):
        def oldest_first(self) -> list[Any]:
            rows = super().oldest_first()
            _collect(recorder.clear)
            return rows

    recorder._entries = Collected(recorder.max_entries, 25)  # pyright: ignore[reportPrivateUsage]
    for _ in range(3):
        recorder.record("select 1", duration_ns=1_000_000, thread="main", connection_id="c1", dialect=Dialect.SQLITE)

    assert recorder.count_for_connection("c1", 0) == 3


def test_a_finalizer_that_clears_mid_record_loses_no_aggregate():
    """``move_to_end`` after a ``clear`` from the same thread: the key has gone, and that must not fail the record."""
    recorder = _recorder()
    _record(recorder)

    class Collected(OrderedDict[str, Any]):
        collecting = True

        def get(self, key: str, default: Any = None) -> Any:
            found = super().get(key, default)
            if self.collecting:
                self.collecting = False
                _collect(self.clear)
            return found

    recorder._aggregates = Collected(recorder._aggregates)  # pyright: ignore[reportPrivateUsage]

    assert _finishes(lambda: _record(recorder))
    assert recorder.aggregate_count == 1


@pytest.mark.parametrize("read", [SqlTraceRecorder.totals, SqlTraceRecorder.rows], ids=["totals", "rows"])
def test_a_read_waits_for_no_writer(read: Callable[[SqlTraceRecorder], object]):
    recorder = _recorder()
    _record(recorder)

    with recorder._lock:  # pyright: ignore[reportPrivateUsage]
        assert _finishes(lambda: read(recorder))


def test_a_finalizer_that_runs_sql_during_a_report_does_not_stop_it():
    """The finalizer runs while ``report`` copies a group, so a new group lands mid-loop over the groups."""
    recorder = _recorder()
    _record(recorder, "select 1 from a")
    _record(recorder, "select 1 from b")  # a second group: the iterator checks a change only before a next item

    class Collecting:
        def __init__(self, aggregate: Any) -> None:
            self.aggregate, self.collecting = aggregate, True

        def __getattr__(self, name: str) -> Any:
            if self.collecting:
                self.collecting = False
                _collect(lambda: _record(recorder, "select 1 from c"))
            return getattr(self.aggregate, name)

    groups = recorder._aggregates  # pyright: ignore[reportPrivateUsage]
    first = next(iter(groups))
    groups[first] = Collecting(groups[first])  # pyright: ignore[reportArgumentType]
    errors: list[RuntimeError] = []

    def report() -> None:
        try:
            recorder.report([])
        except RuntimeError as error:
            errors.append(error)

    assert _finishes(report)
    assert errors == []


def test_a_report_waits_for_a_writer_so_it_reads_one_view():
    """A writer holds the lock between the ring and the groups: a report read then would see a row with no group."""
    recorder = _recorder()
    _record(recorder)
    finished = threading.Event()

    with recorder._lock:  # pyright: ignore[reportPrivateUsage]
        threading.Thread(target=lambda: (recorder.report([]), finished.set()), daemon=True).start()
        assert not finished.wait(0.5), "report read the recorder while a writer held it"


def test_the_slowest_select_is_read_whole():
    """``totals`` reads no lock, so the slowest select's time and text are published as one value."""
    recorder = _recorder()
    recorder.record("select 1", duration_ns=5_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE)

    totals = recorder.totals()

    assert (totals.max_millis, totals.max_sql) == (5, "select ?")


def test_clear_resets_the_slowest_select():
    recorder = _recorder()
    recorder.record("select 1", duration_ns=5_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE)
    recorder.clear()

    totals = recorder.totals()

    assert (totals.max_millis, totals.max_sql) == (0, None)


# --- issue #320: same-thread reentry across the eight windows in _store / _update_aggregate -------------------------


Groups = OrderedDict[str, Any]


def _select(table: str) -> str:
    return f"select id from {table}"


def _executions(recorder: SqlTraceRecorder) -> dict[str, int]:
    return {group["sql"].rsplit(" ", 1)[-1]: group["executions"] for group in recorder.report([])["topStatements"]}


def _ring_counts(recorder: SqlTraceRecorder) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in recorder.report([])["entries"]:
        table = entry["sql"].rsplit(" ", 1)[-1]
        counts[table] = counts.get(table, 0) + 1
    return counts


def _during_lookup(recorder: SqlTraceRecorder, action: Callable[[Groups, str], object]) -> list[str]:
    """Run ``action`` in a same-thread finalizer on the first ``get`` that finds a group."""
    fired: list[str] = []

    class Collected(Groups):
        def get(self, key: str, default: Any = None) -> Any:
            found = super().get(key, default)
            if not fired and found is not None:
                fired.append(key)
                _collect(lambda: action(self, key))
            return found

    recorder._aggregates = Collected(recorder._aggregates)  # pyright: ignore[reportPrivateUsage]
    return fired


def test_reentry_during_aggregate_init_counts_every_execution(monkeypatch: pytest.MonkeyPatch):
    """Window 1: ``_Aggregate`` constructor for a new shape while a finalizer records the same shape."""
    recorder = _recorder()
    real_aggregate = sqltrace._Aggregate  # pyright: ignore[reportPrivateUsage]
    fired: list[bool] = []

    def hooked_aggregate(sql: str, category: str) -> Any:
        if not fired:
            fired.append(True)
            _collect(lambda: _record(recorder, _select("a")))
        return real_aggregate(sql, category)

    monkeypatch.setattr(sqltrace, "_Aggregate", hooked_aggregate)

    assert _finishes(lambda: _record(recorder, _select("a")))
    assert fired
    assert _executions(recorder) == {"a": 2}
    assert _ring_counts(recorder) == {"a": 2}
    assert recorder.totals().statements == 2


@pytest.mark.parametrize("mode", ["cleared", "evicted"])
def test_reentry_during_lookup_after_clear_or_eviction_does_not_restore_old_counts(mode: str):
    """Window 2: lookup interrupted by ``clear()`` or eviction must not restore the group's pre-existing counts."""
    recorder = _recorder()
    _record(recorder, _select("a"))
    _record(recorder, _select("a"))

    if mode == "cleared":
        fired = _during_lookup(recorder, lambda _groups, _key: recorder.clear())
        assert _finishes(lambda: _record(recorder, _select("a")))
        assert fired
        assert _executions(recorder) == {}
        assert recorder.rows() == []
        assert recorder.totals().statements == 3
    else:
        for i in range(MAX_AGGREGATES - 1):
            _record(recorder, _select(f"t{i}"))

        def evict_all(_groups: Groups, _key: str) -> None:
            for j in range(MAX_AGGREGATES):
                _record(recorder, _select(f"x{j}"))

        fired = _during_lookup(recorder, evict_all)
        assert _finishes(lambda: _record(recorder, _select("a")))
        assert fired
        assert recorder.aggregate_count == MAX_AGGREGATES
        _record(recorder, _select("a"))
        _record(recorder, _select("a"))
        assert _executions(recorder).get("a") == 2


def test_reentry_during_lookup_with_one_other_group_keeps_statement_group():
    """Window 3: lookup when the group is removed and exactly one other group remains."""
    recorder = _recorder()
    _record(recorder, _select("a"))
    _record(recorder, _select("b"))
    fired = _during_lookup(recorder, lambda groups, key: groups.pop(key, None))

    assert _finishes(lambda: _record(recorder, _select("a")))
    assert fired
    assert _executions(recorder) == {"a": 1, "b": 1}


def test_reentry_during_lookup_recording_same_shape_counts_on_held_group():
    """Window 4: lookup interrupted by eviction and re-creation of the same shape counts on the held group."""
    recorder = _recorder()
    _record(recorder, _select("a"))
    for i in range(MAX_AGGREGATES - 1):
        _record(recorder, _select(f"t{i}"))

    def evict_and_rerecord(_groups: Groups, _key: str) -> None:
        _record(recorder, _select("x"))
        _record(recorder, _select("a"))

    fired = _during_lookup(recorder, evict_and_rerecord)

    assert _finishes(lambda: _record(recorder, _select("a")))
    assert fired
    assert recorder.aggregate_count == MAX_AGGREGATES
    assert _executions(recorder).get("a") == 3


def test_reentry_during_lookup_at_cap_never_exceeds_max_aggregates():
    """Window 5: lookup at the 500-group cap while a finalizer inserts a new shape keeps the cap."""
    recorder = _recorder()
    for i in range(MAX_AGGREGATES):
        _record(recorder, _select(f"t{i}"))
    fired = _during_lookup(recorder, lambda _groups, _key: _record(recorder, _select("x")))

    assert _finishes(lambda: _record(recorder, _select("t0")))
    assert fired
    _record(recorder, _select("y"))
    assert recorder.aggregate_count == MAX_AGGREGATES
    assert _executions(recorder).get("t0") == 2


def test_reentry_clear_before_eviction_popitem_does_not_raise():
    """Window 6: ``clear()`` between the cap check and ``popitem`` must not raise ``KeyError`` out of ``record``."""
    recorder = _recorder()
    for i in range(MAX_AGGREGATES):
        _record(recorder, _select(f"t{i}"))
    fired: list[bool] = []

    class Collected(Groups):
        def popitem(self, last: bool = True) -> tuple[str, Any]:
            if not fired:
                fired.append(True)
                _collect(recorder.clear)
            return super().popitem(last)

    recorder._aggregates = Collected(recorder._aggregates)  # pyright: ignore[reportPrivateUsage]
    errors: list[Exception] = []

    def record_new() -> None:
        try:
            _record(recorder, _select("x"))
        except Exception as error:
            errors.append(error)

    assert _finishes(record_new)
    assert fired
    assert errors == []
    assert recorder.aggregate_count == 0
    assert recorder.rows() == []


def test_reentry_during_max_duration_keeps_true_max(monkeypatch: pytest.MonkeyPatch):
    """Window 7: ``max()`` in the duration update must not let an older value overwrite a slower nested execution."""
    recorder = _recorder()
    recorder.record(_select("a"), duration_ns=5_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE)
    real_max = max
    fired: list[bool] = []

    def hooked_max(first: int, second: int) -> int:
        result = real_max(first, second)
        if not fired:
            fired.append(True)
            _collect(
                lambda: recorder.record(
                    _select("a"), duration_ns=50_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE
                )
            )
        return result

    monkeypatch.setattr(sqltrace, "max", hooked_max, raising=False)

    assert _finishes(
        lambda: recorder.record(
            _select("a"), duration_ns=10_000_000, thread="main", connection_id=None, dialect=Dialect.SQLITE
        )
    )
    assert fired
    group = recorder.report([])["topStatements"][0]
    assert group["executions"] == 3
    assert group["maxDurationMillis"] == 50
    assert group["totalDurationMillis"] == 65


@pytest.mark.parametrize("post_clear", [False, True], ids=["clear_only", "clear_then_record"])
def test_reentry_clear_between_ring_append_and_group_update_leaves_no_orphan_group(post_clear: bool):
    """Window 8: ``clear()`` between ring append and group update leaves only post-clear groups with ring rows."""
    recorder = _recorder()
    fired: list[bool] = []

    class Collected(TieredBuffer[Any]):
        def add(self, row: Any, flagged: bool, request: bool = False) -> None:
            super().add(row, flagged, request)
            if not fired:
                fired.append(True)

                def on_clear() -> None:
                    recorder.clear()
                    if post_clear:
                        _record(recorder, _select("b"))

                _collect(on_clear)

    recorder._entries = Collected(recorder.max_entries, 25)  # pyright: ignore[reportPrivateUsage]

    assert _finishes(lambda: _record(recorder, _select("a")))
    assert fired
    expected = {"b": 1} if post_clear else {}
    assert _executions(recorder) == expected
    assert _ring_counts(recorder) == expected
