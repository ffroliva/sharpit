"""Tests for ``TransactionWindows`` (BootUI ``TransactionWindows.java:15-123`` + D-async)."""

from __future__ import annotations

import pytest

from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows


def _tx(
    *,
    start_nanos: int = 100,
    duration_nanos: int = 100,
    thread: str | None = "main",
    nested: bool = False,
    savepoint: bool = False,
    rolled_back: bool = False,
    begun: bool = True,
    boundary_known: bool = True,
    failure_class: str | None = None,
) -> dict[str, object]:
    return {
        "source": "transaction",
        "method": "OrderService.place",
        "startNanos": start_nanos,
        "durationNanos": duration_nanos,
        "thread": thread,
        "nested": nested,
        "savepoint": savepoint,
        "rolledBack": rolled_back,
        "begun": begun,
        "boundaryKnown": boundary_known,
        "failureClass": failure_class,
    }


def _sql(
    *,
    completed_nanos: int | None = 150,
    thread: str | None = "main",
    provenance: str = "EXECUTION",
) -> dict[str, object]:
    event: dict[str, object] = {
        "source": "sql",
        "sql": "insert into orders values (?)",
        "thread": thread,
        "provenance": provenance,
    }
    if completed_nanos is not None:
        event["completedNanos"] = completed_nanos
    return event


# ported: TransactionPlacementObservationsTests.aFailedBeginDoesNotEstablishATransactionWindow
def test_a_failed_begin_does_not_establish_a_window() -> None:
    failed = _tx(
        start_nanos=-1,
        duration_nanos=100,
        begun=False,
        boundary_known=False,
        failure_class="BeginException",
    )
    windows = TransactionWindows([failed])
    assert windows.windows == ()
    assert windows.first("main") is None
    assert windows.of(failed) is None
    assert windows.complete is True


def test_a_transaction_without_a_monotonic_interval_makes_the_set_incomplete() -> None:
    missing_start = _tx(start_nanos=-1, duration_nanos=100)
    missing_duration = _tx(start_nanos=100, duration_nanos=-1)
    valid = _tx(start_nanos=200, duration_nanos=50)

    for bad in (missing_start, missing_duration):
        windows = TransactionWindows([bad, valid])
        assert windows.complete is False
        assert [w.event for w in windows.windows] == [valid]
        assert windows.can_place(_sql(completed_nanos=220)) is False


def test_innermost_picks_the_smallest_window_and_committing_the_smallest_independent_one() -> None:
    outer = _tx(start_nanos=100, duration_nanos=200)
    requires_new = _tx(start_nanos=120, duration_nanos=60, nested=True)
    savepoint = _tx(start_nanos=200, duration_nanos=60, nested=True, savepoint=True)
    windows = TransactionWindows([requires_new, savepoint, outer])

    assert windows.complete is True
    first = windows.first("main")
    assert first is not None
    assert first.event is outer
    assert windows.of(outer) is first
    assert windows.of(_tx()) is None

    in_requires_new = _sql(completed_nanos=150)
    inner = windows.innermost(in_requires_new)
    committing = windows.committing(in_requires_new)
    assert inner is not None
    assert inner.event is requires_new
    assert committing is not None
    assert committing.event is requires_new

    in_savepoint = _sql(completed_nanos=230)
    inner_sp = windows.innermost(in_savepoint)
    committing_sp = windows.committing(in_savepoint)
    assert inner_sp is not None
    assert inner_sp.event is savepoint
    assert committing_sp is not None
    assert committing_sp.event is outer

    outside = _sql(completed_nanos=350)
    assert windows.innermost(outside) is None
    assert windows.committing(outside) is None


def test_a_statement_without_completed_nanos_cannot_be_placed() -> None:
    windows = TransactionWindows([_tx(start_nanos=100, duration_nanos=100)])

    assert windows.can_place(_sql(completed_nanos=150)) is True
    assert windows.can_place(_sql(completed_nanos=-1)) is False
    assert windows.can_place(_sql(completed_nanos=None)) is False
    assert windows.can_place(_sql(completed_nanos=150, provenance="PREPARATION")) is False


def test_a_window_on_another_thread_does_not_contain_the_statement() -> None:
    tx = _tx(start_nanos=100, duration_nanos=100, thread="worker-1")
    windows = TransactionWindows([tx])
    win = windows.of(tx)
    assert win is not None

    other_thread = _sql(completed_nanos=150, thread="worker-2")
    assert win.contains(other_thread, 150) is False
    assert windows.innermost(other_thread) is None
    assert windows.committing(other_thread) is None

    no_thread = _sql(completed_nanos=150, thread=None)
    assert win.contains(no_thread, 150) is True


def test_partially_overlapping_independent_same_thread_windows_make_the_set_incomplete() -> None:
    first = _tx(start_nanos=100, duration_nanos=100, thread="asyncio-loop")
    second = _tx(start_nanos=150, duration_nanos=100, thread="asyncio-loop")
    windows = TransactionWindows([first, second])

    assert windows.complete is False
    assert windows.can_place(_sql(completed_nanos=175, thread="asyncio-loop")) is False

    # Different threads or touching sequential windows remain complete.
    cross_thread = TransactionWindows([first, _tx(start_nanos=150, duration_nanos=100, thread="worker-2")])
    assert cross_thread.complete is True
    sequential = TransactionWindows([first, _tx(start_nanos=200, duration_nanos=100, thread="asyncio-loop")])
    assert sequential.complete is True


def test_contained_unnested_independent_windows_are_incomplete() -> None:
    outer = _tx(start_nanos=100, duration_nanos=200, thread="asyncio-loop")
    inner = _tx(start_nanos=150, duration_nanos=50, thread="asyncio-loop")
    windows = TransactionWindows([outer, inner])

    assert windows.complete is False
    in_inner = _sql(completed_nanos=175, thread="asyncio-loop")
    assert windows.can_place(in_inner) is False

    savepoint = _tx(start_nanos=150, duration_nanos=50, thread="asyncio-loop", nested=True, savepoint=True)
    with_savepoint = TransactionWindows([outer, savepoint])
    assert with_savepoint.complete is True
    assert with_savepoint.can_place(in_inner) is True
    committing = with_savepoint.committing(in_inner)
    assert committing is not None
    assert committing.event is outer


def test_a_write_on_a_thread_without_any_transaction_window_marks_placement_incomplete() -> None:
    tx = _tx(start_nanos=100, duration_nanos=100, thread="asyncio-loop")
    write_loop = _sql(completed_nanos=120, thread="asyncio-loop")
    write_worker = _sql(completed_nanos=150, thread="AnyIO worker thread")

    windows = TransactionWindows([tx], [write_loop, write_worker])
    assert windows.complete is False
    assert windows.can_place(write_loop) is False
    assert windows.can_place(write_worker) is False

    no_tx = TransactionWindows([], [write_worker])
    assert no_tx.complete is True
    assert no_tx.can_place(write_worker) is True


def test_a_write_inside_another_threads_window_and_outside_its_own_marks_placement_incomplete() -> None:
    worker_tx = _tx(start_nanos=100, duration_nanos=100, thread="AnyIO worker thread")
    loop_tx = _tx(start_nanos=300, duration_nanos=100, thread="asyncio-loop")
    loop_write_in_worker_tx = _sql(completed_nanos=150, thread="asyncio-loop")
    loop_read_in_loop_tx = _sql(completed_nanos=350, thread="asyncio-loop")
    loop_read_in_loop_tx["sql"] = "select count(*) from orders"

    windows = TransactionWindows([worker_tx, loop_tx], [loop_write_in_worker_tx, loop_read_in_loop_tx])
    assert windows.complete is False
    assert windows.can_place(loop_write_in_worker_tx) is False


def test_zero_length_window_strictly_inside_outer_is_covered_by_containment() -> None:
    outer = _tx(start_nanos=100, duration_nanos=100, thread="asyncio-loop")
    zero_inside = _tx(start_nanos=150, duration_nanos=0, thread="asyncio-loop")
    assert TransactionWindows([outer, zero_inside]).complete is False
    assert TransactionWindows([zero_inside, outer]).complete is False

    zero_savepoint = _tx(start_nanos=150, duration_nanos=0, thread="asyncio-loop", nested=True, savepoint=True)
    assert TransactionWindows([outer, zero_savepoint]).complete is True

    zero_touching = _tx(start_nanos=100, duration_nanos=0, thread="asyncio-loop")
    assert TransactionWindows([zero_touching, outer]).complete is True


@pytest.mark.xfail(strict=True, reason="fix3")
def test_window_covers_begin_and_end_threads() -> None:
    tx = _tx(start_nanos=100, duration_nanos=100, thread="AnyIO worker thread")
    tx["endThread"] = "asyncio-loop"
    write_on_end = _sql(completed_nanos=150, thread="asyncio-loop")

    windows = TransactionWindows([tx], [write_on_end])
    assert windows.complete is True
    assert windows.can_place(write_on_end) is True
    committing = windows.committing(write_on_end)
    assert committing is not None
    assert committing.event is tx

    write_on_third = _sql(completed_nanos=150, thread="other-worker")
    assert TransactionWindows([tx], [write_on_third]).complete is False

