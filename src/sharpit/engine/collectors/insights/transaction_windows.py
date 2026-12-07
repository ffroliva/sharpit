"""Transaction windows for a single request (BootUI ``TransactionWindows.java:15-123``).

A transaction or statement without a monotonic time cannot be placed. Deviation (D-async): two independent
same-thread windows whose intervals overlap or contain one another without savepoint/nested markers mark the window
set incomplete.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from sharpit.engine.collectors.insights.sql_readability import read_statement


def _int_value(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _thread_name(event: Mapping[str, object]) -> str | None:
    thread = event.get("thread")
    return thread if isinstance(thread, str) and thread else None


@dataclass(frozen=True, eq=False, slots=True)
class Window:
    """One transaction of the request."""

    event: Mapping[str, object]
    start_nanos: int
    end_nanos: int

    @property
    def thread(self) -> str | None:
        return _thread_name(self.event)

    @property
    def begun(self) -> bool:
        return self.event.get("begun", True) is True

    @property
    def boundary_known(self) -> bool:
        return self.event.get("boundaryKnown", self.begun) is True

    @property
    def savepoint(self) -> bool:
        return self.event.get("savepoint", False) is True

    @property
    def nested(self) -> bool:
        return self.event.get("nested", False) is True

    @property
    def rolled_back(self) -> bool:
        return self.event.get("rolledBack", False) is True

    @property
    def independent(self) -> bool:
        return self.begun and self.boundary_known and not self.savepoint

    def contains(self, statement: Mapping[str, object], completed_nanos: int) -> bool:
        stmt_thread = _thread_name(statement)
        return self.start_nanos <= completed_nanos <= self.end_nanos and (
            self.thread is None or stmt_thread is None or self.thread == stmt_thread
        )

    def span(self) -> int:
        return self.end_nanos - self.start_nanos


def _unnested_overlap(first: Window, second: Window) -> bool:
    if not (first.independent and second.independent):
        return False
    if first.thread is not None and second.thread is not None and first.thread != second.thread:
        return False
    if first.end_nanos <= second.start_nanos or second.end_nanos <= first.start_nanos:
        return (first.start_nanos == first.end_nanos and second.start_nanos < first.start_nanos < second.end_nanos) or (
            second.start_nanos == second.end_nanos and first.start_nanos < second.start_nanos < first.end_nanos
        )
    if first.start_nanos <= second.start_nanos and second.end_nanos <= first.end_nanos:
        return not second.nested
    if second.start_nanos <= first.start_nanos and first.end_nanos <= second.end_nanos:
        return not first.nested
    return True


def _has_unnested_overlap(windows: Sequence[Window]) -> bool:
    return any(
        _unnested_overlap(first, second) for index, first in enumerate(windows) for second in windows[index + 1 :]
    )


def _is_executed_write(stmt: Mapping[str, object]) -> bool:
    return (
        stmt.get("provenance") == "EXECUTION"
        and isinstance((sql := stmt.get("sql")), str)
        and read_statement(sql).is_write
    )


def _has_unwindowed_write(windows: Sequence[Window], sql_events: Iterable[Mapping[str, object]]) -> bool:
    if not windows:
        return False
    all_threads_known = all(window.thread is not None for window in windows)
    window_threads = {window.thread for window in windows} if all_threads_known else set()
    for stmt in sql_events:
        if not _is_executed_write(stmt):
            continue
        stmt_thread = _thread_name(stmt)
        if stmt_thread is None:
            continue
        if all_threads_known and stmt_thread not in window_threads:
            return True
        completed = _int_value(stmt.get("completedNanos"))
        if (
            completed is not None
            and completed >= 0
            and any(w.start_nanos <= completed <= w.end_nanos for w in windows)
            and not any(w.contains(stmt, completed) for w in windows)
        ):
            return True
    return False


class TransactionWindows:
    """The transactions of one request as monotonic intervals per thread."""

    def __init__(
        self,
        events: Iterable[Mapping[str, object]],
        sql_events: Iterable[Mapping[str, object]] = (),
    ) -> None:
        built: list[Window] = []
        placed = True
        for event in events:
            if event.get("begun", True) is not True:
                continue
            start_nanos = _int_value(event.get("startNanos"))
            duration_nanos = _int_value(event.get("durationNanos"))
            if start_nanos is None or start_nanos < 0 or duration_nanos is None or duration_nanos < 0:
                placed = False
                continue
            built.append(Window(event=event, start_nanos=start_nanos, end_nanos=start_nanos + duration_nanos))
        if placed and (_has_unnested_overlap(built) or _has_unwindowed_write(built, sql_events)):
            placed = False
        self._windows = tuple(built)
        self._complete = placed

    @property
    def complete(self) -> bool:
        """Whether every transaction of the request has a usable, non-interleaved monotonic interval."""
        return self._complete

    @property
    def windows(self) -> tuple[Window, ...]:
        """The transactions of the request that have a monotonic interval, in recorded order."""
        return self._windows

    def first(self, thread: str | None = None) -> Window | None:
        """The outermost transaction of ``thread`` (or any thread when ``None``) that began first."""
        found: Window | None = None
        for window in self._windows:
            if thread is not None and window.thread is not None and thread != window.thread:
                continue
            if (
                found is None
                or window.start_nanos < found.start_nanos
                or (window.start_nanos == found.start_nanos and window.end_nanos > found.end_nanos)
            ):
                found = window
        return found

    def of(self, transaction: Mapping[str, object]) -> Window | None:
        """The interval of ``transaction``, or ``None`` when it has none."""
        for window in self._windows:
            if window.event is transaction:
                return window
        return None

    def can_place(self, statement: Mapping[str, object]) -> bool:
        """Whether ``statement`` can be placed: executed with a monotonic completion and a complete window set."""
        completed = _int_value(statement.get("completedNanos"))
        return (
            self._complete and statement.get("provenance") == "EXECUTION" and completed is not None and completed >= 0
        )

    def innermost(self, statement: Mapping[str, object]) -> Window | None:
        """The innermost transaction containing ``statement``, or ``None`` when outside all of them."""
        return self._innermost(statement, independent_only=False)

    def committing(self, statement: Mapping[str, object]) -> Window | None:
        """The innermost physical transaction (not a savepoint) containing ``statement``, or ``None``."""
        return self._innermost(statement, independent_only=True)

    def _innermost(self, statement: Mapping[str, object], *, independent_only: bool) -> Window | None:
        completed = _int_value(statement.get("completedNanos"))
        if completed is None or completed < 0:
            return None
        found: Window | None = None
        for window in self._windows:
            if (
                (not independent_only or window.independent)
                and window.contains(statement, completed)
                and (found is None or window.span() < found.span())
            ):
                found = window
        return found
