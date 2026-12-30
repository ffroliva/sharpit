"""Transaction windows for a single request (BootUI ``TransactionWindows.java:15-123``).

A transaction or statement without a monotonic time cannot be placed. Deviation (D-async): two independent
same-thread windows whose intervals overlap or contain one another without savepoint/nested markers mark the window
set incomplete.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from operator import attrgetter, itemgetter

from sharpit.engine.collectors.insights.requests import events_by_request
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement


def _int_value(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _optional_thread(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _thread_name(event: Mapping[str, object]) -> str | None:
    return _optional_thread(event.get("thread"))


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
    def end_thread(self) -> str | None:
        return _optional_thread(self.event.get("endThread"))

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

    def covers_thread(self, thread: str | None) -> bool:
        return self.thread is None or thread is None or thread == self.thread or thread == self.end_thread

    def contains(self, statement: Mapping[str, object], completed_nanos: int) -> bool:
        return self.start_nanos <= completed_nanos <= self.end_nanos and self.covers_thread(_thread_name(statement))

    def span(self) -> int:
        return self.end_nanos - self.start_nanos


def _shares_thread(first: Window, second: Window) -> bool:
    if first.thread is None or second.thread is None:
        return True
    first_threads = {first.thread} if first.end_thread is None else {first.thread, first.end_thread}
    second_threads = {second.thread} if second.end_thread is None else {second.thread, second.end_thread}
    return bool(first_threads & second_threads)


def _unnested_overlap(first: Window, second: Window) -> bool:
    if not (first.independent and second.independent):
        return False
    if not _shares_thread(first, second):
        return False
    if first.end_nanos <= second.start_nanos or second.end_nanos <= first.start_nanos:
        return False
    if first.start_nanos <= second.start_nanos and second.end_nanos <= first.end_nanos:
        return not second.nested
    if second.start_nanos <= first.start_nanos and first.end_nanos <= second.end_nanos:
        return not first.nested
    return True


def _has_unnested_overlap(ordered: Sequence[Window]) -> bool:
    """``ordered`` by start: a window meets only those that start before it ends, so the rest are not compared."""
    for index, first in enumerate(ordered):
        for position in range(index + 1, len(ordered)):
            second = ordered[position]
            if second.start_nanos >= first.end_nanos:
                break
            if _unnested_overlap(first, second):
                return True
    return False


def _open_at(
    ordered: Sequence[Window], statements: Iterable[Mapping[str, object]]
) -> Iterator[tuple[Mapping[str, object], list[Window]]]:
    """Each statement that has a monotonic end, with the windows open at it, whatever their thread. Both are walked once
    in time order, so the work follows the windows open together and not all windows for each statement."""
    timed = [
        (completed, stmt)
        for stmt in statements
        if (completed := _int_value(stmt.get("completedNanos"))) is not None and completed >= 0
    ]
    timed.sort(key=itemgetter(0))
    open_now: list[Window] = []
    following = 0
    for completed, stmt in timed:
        while following < len(ordered) and ordered[following].start_nanos <= completed:
            open_now.append(ordered[following])
            following += 1
        open_now = [window for window in open_now if window.end_nanos >= completed]
        yield stmt, open_now


def _is_executed_write(stmt: Mapping[str, object]) -> bool:
    return (
        stmt.get("provenance") == "EXECUTION"
        and isinstance((sql := stmt.get("sql")), str)
        and read_statement(sql).is_write
    )


def _window_threads(windows: Sequence[Window]) -> set[str] | None:
    if any(window.thread is None for window in windows):
        return None
    return {t for window in windows for t in (window.thread, window.end_thread) if t is not None}


def _has_unwindowed_write(ordered: Sequence[Window], sql_events: Iterable[Mapping[str, object]]) -> bool:
    if not ordered:
        return False
    writes = [stmt for stmt in sql_events if _thread_name(stmt) is not None and _is_executed_write(stmt)]
    threads = _window_threads(ordered)
    if threads is not None and any(_thread_name(stmt) not in threads for stmt in writes):
        return True
    return any(
        open_now and not any(window.covers_thread(_thread_name(stmt)) for window in open_now)
        for stmt, open_now in _open_at(ordered, writes)
    )


_Placement = tuple[Window | None, Window | None]  # the innermost transaction, and the innermost physical one
_OUTSIDE: _Placement = (None, None)


class TransactionWindows:
    """The transactions of one request as monotonic intervals per thread."""

    def __init__(
        self,
        events: Iterable[Mapping[str, object]],
        sql_events: Iterable[Mapping[str, object]] = (),
    ) -> None:
        self._sql = tuple(sql_events)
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
        self._ordered = sorted(built, key=attrgetter("start_nanos"))  # stable: at one start, in recorded order
        if placed and (_has_unnested_overlap(self._ordered) or _has_unwindowed_write(self._ordered, self._sql)):
            placed = False
        self._windows = tuple(built)
        self._by_event = {id(window.event): window for window in built}
        self._numbers = {window: number for number, window in enumerate(built, start=1)}
        self._complete = placed

    @property
    def complete(self) -> bool:
        """Whether every transaction of the request has a usable, non-interleaved monotonic interval."""
        return self._complete

    @property
    def windows(self) -> tuple[Window, ...]:
        """The transactions of the request that have a monotonic interval, in recorded order."""
        return self._windows

    def number(self, window: Window) -> int:
        """The place of ``window`` in recorded order, from 1."""
        return self._numbers[window]

    def first(self, thread: str | None = None) -> Window | None:
        """The outermost transaction of ``thread`` (or any thread when ``None``) that began first."""
        found: Window | None = None
        for window in self._windows:
            if not window.covers_thread(thread):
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
        return self._by_event.get(id(transaction))

    def inside(self, window: Window) -> Iterator[Window]:
        """The other windows whose interval lies within ``window``'s."""
        for position in range(
            bisect_left(self._ordered, window.start_nanos, key=attrgetter("start_nanos")), len(self._ordered)
        ):
            other = self._ordered[position]
            if other.start_nanos > window.end_nanos:
                return
            if other is not window and other.end_nanos <= window.end_nanos:
                yield other

    def containing(
        self, statements: Iterable[Mapping[str, object]]
    ) -> Iterator[tuple[Mapping[str, object], list[Window]]]:
        """Each statement that has a monotonic end, with the windows that contain it."""
        for stmt, open_now in _open_at(self._ordered, statements):
            thread = _thread_name(stmt)
            yield stmt, [window for window in open_now if window.covers_thread(thread)]

    def can_place(self, statement: Mapping[str, object]) -> bool:
        """Whether ``statement`` can be placed: executed with a monotonic completion and a complete window set."""
        completed = _int_value(statement.get("completedNanos"))
        return (
            self._complete and statement.get("provenance") == "EXECUTION" and completed is not None and completed >= 0
        )

    def innermost(self, statement: Mapping[str, object]) -> Window | None:
        """The innermost transaction containing ``statement``, or ``None`` when outside all of them."""
        return self._placement(statement)[0]

    def committing(self, statement: Mapping[str, object]) -> Window | None:
        """The innermost physical transaction (not a savepoint) containing ``statement``, or ``None``."""
        return self._placement(statement)[1]

    @cached_property
    def _placements(self) -> dict[int, _Placement]:
        """The place of each statement of the request by its identity (``_sql`` keeps the statements alive)."""
        return {id(stmt): self._shortest(around) for stmt, around in self.containing(self._sql)}

    def _placement(self, statement: Mapping[str, object]) -> _Placement:
        if not self._windows:
            return _OUTSIDE
        known = self._placements.get(id(statement))
        if known is not None:
            return known
        return next((self._shortest(around) for _, around in self.containing((statement,))), _OUTSIDE)

    def _shortest(self, around: Sequence[Window]) -> _Placement:
        """The shortest of ``around`` and the shortest physical one; of equals, the one recorded first."""
        if len(around) < 2:  # as in most requests
            only = around[0] if around else None
            return only, only if only is not None and only.independent else None

        def order(window: Window) -> tuple[int, int]:
            return window.span(), self._numbers[window]

        physical = [window for window in around if window.independent]
        return min(around, key=order, default=None), min(physical, key=order, default=None)


NO_TRANSACTIONS = TransactionWindows(())


def windows_by_request(snapshot: Snapshot) -> dict[str, TransactionWindows]:
    """``Snapshot.transaction_windows``; a request without a transaction is absent: ``NO_TRANSACTIONS``."""
    sql = events_by_request(snapshot, "sql")
    return {
        request_id: TransactionWindows(transactions, sql.get(request_id, ()))
        for request_id, transactions in events_by_request(snapshot, "transaction").items()
    }
