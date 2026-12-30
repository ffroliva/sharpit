"""Transactions captured from SQLAlchemy connection events, without querying the database."""

from __future__ import annotations

import itertools
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine import otel, sqla
from sharpit.engine.capture import transaction_journal
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, keep_request, record_if_failed, request_ended
from sharpit.engine.capture.journal import NULL_SINK, JournalSink
from sharpit.engine.capture.sqltrace import UNKNOWN_COUNT, SqlTraceRecorder, call_site
from sharpit.engine.capture.streams import ChangeStream
from sharpit.engine.capture.transaction_rows import ROW_TEMPLATE, failed, shown
from sharpit.engine.masking import Masker
from sharpit.engine.sources import dispatch
from sharpit.engine.sqla.dialect_source import exception_dialect
from sharpit.engine.sqla.events import add_pool_listener
from sharpit.engine.sqla.session_events import used_by_session
from sharpit.engine.sqltext import Dialect, error_text

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

STATUSES = frozenset(("COMMITTED", "ROLLED_BACK", "UNKNOWN"))
PAUSED = "Recording is paused. Resume it to capture new transactions."
NO_SQL_TRACE = "SQL Trace is not active, so SQL statement/connection counts are not correlated."

REPORT_KEYS = (
    "available",
    "unavailableReason",
    "capturing",
    "bufferSize",
    "totalCaptured",
    "slowTransactionThresholdMillis",
    "connectionHoldThresholdMillis",
    "stats",
    "entries",
    "warnings",
)
STATS_KEYS = (
    "totalTransactions",
    "totalDurationMillis",
    "maxDurationMillis",
    "avgDurationMillis",
    "slowTransactions",
    "connectionHeldTransactions",
    "committedCount",
    "rolledBackCount",
    "unknownCount",
    "nestedCount",
    "evicted",
)
ENTRY_KEYS = (
    "id",
    "methodName",
    "propagation",
    "isolation",
    "status",
    "startTimestamp",
    "endTimestamp",
    "durationMillis",
    "parentId",
    "thread",
    "traceId",
    "sqlStatementCount",
    "connectionCount",
    "readOnly",
    "slow",
    "connectionHeld",
    "errorMessage",
)


def _empty_stats() -> dict[str, int | float]:
    return dict.fromkeys(STATS_KEYS, 0)


def unavailable_report(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "unavailableReason": reason,
        "capturing": False,
        "bufferSize": 0,
        "totalCaptured": 0,
        "slowTransactionThresholdMillis": 0,
        "connectionHoldThresholdMillis": 0,
        "stats": _empty_stats(),
        "entries": [],
        "warnings": [],
    }


def context_report(ctx: SharpitContext) -> dict[str, Any]:
    """Read a snapshot of the captured transactions."""
    recorder = ctx.capture.transactions
    if not isinstance(recorder, TransactionRecorder):
        reason = (
            "Transactions are disabled via SHARPIT_TRANSACTIONS_ENABLED=false"
            if not ctx.settings.transactions_enabled
            else "Transaction capture is not installed"
        )
        return unavailable_report(reason)
    report = recorder.report()
    report["warnings"] += ctx.capture.left_out()
    return report


class TransactionRecorder:
    """A bounded transaction ring. Event callbacks mutate rows; report-time work only reads cached rows."""

    def __init__(
        self,
        masker: Masker,
        *,
        application: Callable[[], Dialect | None],
        max_entries: int = 200,
        slow_threshold_ms: int = 200,
        hold_threshold_ms: int = 500,
        recording: bool = True,
        journal: JournalSink | None = None,
        sql_trace: SqlTraceRecorder | None = None,
    ) -> None:
        self._masker = masker
        self._sql_trace = sql_trace
        self._application = application
        self.max_entries = max(1, max_entries)
        self.slow_threshold_ms = slow_threshold_ms
        self.hold_threshold_ms = hold_threshold_ms
        self.recording = recording
        self._journal_binding: tuple[JournalSink, Callable[..., object] | None] = (NULL_SINK, None)
        self.journal = NULL_SINK if journal is None else journal
        self._context: weakref.ref[SharpitContext] | None = None
        self._entries: deque[dict[str, Any]] = deque()
        self._open: dict[int, dict[str, Any]] = {}
        self._unsettled: dict[int, dict[str, Any]] = {}
        self._committing: dict[int, dict[str, Any]] = {}  # of requests that are not sampled
        self._ids = itertools.count(1)
        self._total = 0
        self._evicted = 0
        self._evicted_open = 0
        self._lock = threading.RLock()
        self.changes = ChangeStream()
        self.ref = weakref.ref(self)  # what ``conn.info`` holds of every open row

    def _count_dropped(
        self,
        journal: JournalSink,
        count: int,
        stubs: Sequence[tuple[dict[str, str | int | bool | None], int, int]] = (),
        *,
        offer_flat: Callable[..., object] | None = None,
    ) -> None:
        if count <= 0 or not journal.accepts(transaction_journal.SOURCE):
            return
        for _ in range(count):
            journal.count_dropped(transaction_journal.SOURCE)
        for packet in stubs:
            self._offer_journal(journal, offer_flat, packet)

    def _evict_open_panel_locked(self) -> None:
        # Open rows may outlive capacity (a long transaction) but never twice it: a connection dropped
        # without an end event would otherwise grow the ring forever.
        stale = self._entries.popleft()
        self._evicted += 1
        self._evicted_open += 1
        row = self._open.get(stale["id"])
        if row is not None:
            if bool(row.get("_journal", True)):
                row["_panel"] = False
            else:
                self._open.pop(stale["id"], None)

    def _evict_open_locked(self) -> tuple[int, Sequence[tuple[dict[str, str | int | bool | None], int, int]]]:
        dropped = 0
        stubs: list[tuple[dict[str, str | int | bool | None], int, int]] = []
        while len(self._open) >= 2 * self.max_entries:
            evicted = self._open.pop(next(iter(self._open)))
            if bool(evicted.get("_journal", True)):
                dropped += 1
                if evicted["_requestId"] is not None or evicted["_otelTraceId"] is not None:
                    stubs.append(transaction_journal.incomplete_packet(evicted))
        return dropped, stubs

    def begin(  # NOSONAR - per-transaction hot path; splitting into a helper adds a call per begin
        self,
        parent: int | None,
        method: str,
        thread: str,
        trace_id: str | None,
        connection_id: str | None,
        request_id: str | None = None,
        otel_trace_id: str | None = None,
        savepoint: bool = False,
        journal_offer: bool = True,
        journal_accepts: bool | None = None,
        sampled: bool = True,
    ) -> int:
        """Open a row. That of a request that is not sampled is not listed or counted until it ends failed or slow."""
        panel = self.recording
        journal, offer_flat = self._journal_binding
        if not panel and not (
            journal_offer
            and (journal.accepts(transaction_journal.SOURCE) if journal_accepts is None else journal_accepts)
        ):
            return -1
        now = time.time_ns()
        start_ns = time.perf_counter_ns()
        with self._lock:
            entry_id = next(self._ids)
            buffered = panel and sampled
            if buffered and len(self._entries) >= self.max_entries:
                self._evict_completed_locked(self.max_entries - 1)
                if len(self._entries) >= 2 * self.max_entries:
                    self._evict_open_panel_locked()
            # the condition of the helper's loop, repeated here to save its call: keep them in step
            dropped, stubs = self._evict_open_locked() if len(self._open) >= 2 * self.max_entries else (0, ())
            row = ROW_TEMPLATE.copy()
            row["id"] = entry_id
            row["methodName"] = method or "unknown"
            row["parentId"] = parent
            row["thread"] = thread
            row["traceId"] = trace_id
            row["_startedNs"] = now
            row["_startNanos"] = start_ns
            row["_connectionId"] = connection_id
            row["_requestId"] = request_id
            row["_otelTraceId"] = otel_trace_id
            row["_panel"] = panel
            row["_inBuffer"] = buffered
            if not sampled:
                row["_handling"] = id(sys.exception())
            row["_savepoint"] = savepoint
            row["_journal"] = journal_offer
            if buffered:
                if self._sql_trace is not None:
                    row["_sql"] = (self._sql_trace.checkout_cursor(), self._sql_trace.recording_epoch)
                self._entries.append(row)
                self._total += 1
            self._open[entry_id] = row
        if dropped:
            self._count_dropped(journal, dropped, stubs, offer_flat=offer_flat)
        return entry_id

    @property
    def journal(self) -> JournalSink:
        return self._journal_binding[0]

    @journal.setter
    def journal(self, value: JournalSink) -> None:
        offer_flat = getattr(value, "offer_flat", None)
        self._journal_binding = (value, offer_flat if callable(offer_flat) else None)

    def attach_journal(self, journal: JournalSink, ctx: SharpitContext) -> None:
        """Bind the runtime journal and owning context weakly so offers run outside locks."""
        self.journal = journal
        self._context = weakref.ref(ctx)

    def _offer_journal(
        self,
        journal: JournalSink,
        offer_flat: Callable[..., object] | None,
        packet: tuple[dict[str, str | int | bool | None], int, int],
    ) -> None:
        event, size, started = packet
        try:
            if offer_flat is not None:
                offer_flat(event, size, started, event["failedOrSlow"])
            else:
                journal.offer(event)
        except Exception as exc:  # noqa: BLE001 - publishing never alters the host's transaction
            ctx = self._context() if self._context is not None else None
            if ctx is not None:
                dispatch._context_failed(ctx, exc, "transaction journal")  # pyright: ignore[reportPrivateUsage]
            else:
                dispatch.routing_failed(exc)

    def fail_begin(self, entry_id: int, error: BaseException | None = None) -> None:
        """Close an open row whose DBAPI begin failed, offering it once with ``begun=False``."""
        self.end(entry_id, "UNKNOWN", error, begun=False)

    def _count_statements(self, row: dict[str, Any]) -> int | None:
        """The statements of the row's connection since its begin, or None (unknown): SQL Trace is off, was paused, or
        no longer holds every row recorded since. Never under this recorder's lock: SQL Trace has its own."""
        trace = self._sql_trace
        if trace is None:
            return None
        start, epoch = row["_sql"]
        if epoch % 2 or epoch != trace.recording_epoch:
            return None
        return trace.count_for_connection(row["_connectionId"], start)

    def _left_out_locked(
        self, entry_id: int, row: dict[str, Any], status: str, error: BaseException | None, end_ns: int, settle: bool
    ) -> bool:
        """Whether the transaction of a request that is not sampled is left out: it is routine, or not decided yet."""
        request_id: str | None = row["_requestId"]
        if request_ended(request_id):
            return False
        slow = 0 < self.slow_threshold_ms * 1_000_000 <= end_ns - row["_startNanos"]
        if slow or error is not None or failed(row, status):
            keep_request(request_id)
            return False
        if status == "ROLLED_BACK":
            thread = threading.current_thread().name
            record_if_failed(request_id, partial(self._record_rollback, entry_id, row, end_ns, time.time_ns(), thread))
        elif settle:
            self._await_commit_locked(entry_id, row)
        return True

    def _await_commit_locked(self, entry_id: int, row: dict[str, Any]) -> None:
        """Hold a routine row until its commit has returned: that can still fail.

        shortcut: SQLAlchemy has no event for a commit that returned, so one that only the commit itself made slow is
        left out, and the journal event of a sampled one does not show it; upgrade when SQLAlchemy gives that event.
        """
        while len(self._committing) >= 2 * self.max_entries:  # a connection that never comes back settles nothing
            self._committing.pop(next(iter(self._committing)))
        self._committing[entry_id] = row

    def _record_rollback(self, entry_id: int, row: dict[str, Any], end_ns: int, now: int, thread: str) -> None:
        """Record what was rolled back in a request that is not sampled: the request has failed since."""
        journal, offer_flat = self._journal_binding
        accepts_journal = journal.accepts(transaction_journal.SOURCE)
        with self._lock:
            packet = self._record_locked(
                entry_id, row, "ROLLED_BACK", None, end_ns, now, thread, accepts_journal, settle=False, begun=True
            )
        if packet is not None:
            self._offer_journal(journal, offer_flat, packet)
        if row["_panel"]:
            self.changes.signal()

    def _record_locked(
        self,
        entry_id: int,
        row: dict[str, Any],
        status: str,
        error: BaseException | None,
        end_ns: int,
        now: int | None,
        thread: str,
        accepts_journal: bool,
        settle: bool,
        begun: bool,
        orm_session: bool | None = None,
    ) -> tuple[dict[str, str | int | bool | None], int, int] | None:
        """List the row that ended at ``end_ns`` (monotonic), ``now`` (epoch, or None to read it); its journal event."""
        panel: bool = row["_panel"]
        if panel:
            self._total += "_handling" in row  # a sampled one was counted when it began
            self._close_locked(row, status, error, now)
            if not row["_inBuffer"]:
                row["_inBuffer"] = True
                self._entries.append(row)
            if settle:
                self._unsettled[entry_id] = row
            if len(self._entries) > self.max_entries:
                self._evict_completed_locked(self.max_entries)
        if not (accepts_journal and row["_journal"]):
            return None
        # The row's clocks and flags are this recorder's own ints, strings and bools: read as stored.
        start_nanos: int = row["_startNanos"]
        duration_nanos = end_ns - start_nanos if end_ns > start_nanos else 0
        slow: bool = row["slow"] if panel else 0 < self.slow_threshold_ms * 1_000_000 <= duration_nanos
        return transaction_journal.event_packet(
            row["_startedNs"] // 1_000_000,
            duration_nanos,
            row["_otelTraceId"],
            row["_requestId"],
            row["thread"],
            thread,
            status == "UNKNOWN" or error is not None or slow,
            row["methodName"],
            status == "ROLLED_BACK",
            row["parentId"] is not None,
            row["_savepoint"],
            start_nanos,
            None if error is None else transaction_journal.failure_class(error),
            begun,
            begun and status != "UNKNOWN",
            orm_session,
        )

    def end(
        self,
        entry_id: int,
        status: str,
        error: BaseException | None = None,
        settle: bool = False,
        begun: bool = True,
        orm_session: bool | None = None,
    ) -> None:
        """Close an open row; ``settle=True`` lets ``settle`` re-close it once the DBAPI commit has returned."""
        if entry_id < 0:
            return
        if status not in STATUSES:
            status = "UNKNOWN"
        journal, offer_flat = self._journal_binding
        accepts_journal = journal.accepts(transaction_journal.SOURCE)
        end_ns = time.perf_counter_ns()
        ending = self._open.get(entry_id)
        statements = self._count_statements(ending) if ending is not None and ending["_panel"] else None
        with self._lock:
            row = self._open.pop(entry_id, None)
            if row is None:
                return
            if "_handling" in row and self._left_out_locked(entry_id, row, status, error, end_ns, settle):
                return
            row["sqlStatementCount"] = statements  # before the end: a report reads it once the row has ended
            thread = threading.current_thread().name
            packet = self._record_locked(
                entry_id, row, status, error, end_ns, None, thread, accepts_journal, settle, begun, orm_session
            )
        if packet is not None:
            self._offer_journal(journal, offer_flat, packet)
        if row["_panel"]:
            self.changes.signal()

    def settle(self, entry_id: int, error: BaseException | None = None) -> None:
        """The DBAPI commit returned (``error`` None) or failed: re-close the row so its duration includes it."""
        if self._committing:
            self._settle_left_out(entry_id, error)
        if entry_id not in self._unsettled:  # the panel is paused, or was cleared: ``end`` ran before this, so no lock
            return
        with self._lock:
            row = self._unsettled.pop(entry_id, None)
            if row is None:
                return
            self._close_locked(row, "COMMITTED" if error is None else "UNKNOWN", error)
        self.changes.signal()

    def _settle_left_out(self, entry_id: int, error: BaseException | None) -> None:
        """Record the row that waited for its commit only when that failed: until this call its connection was held."""
        with self._lock:
            row = self._committing.pop(entry_id, None)
            if row is None or error is None:
                return
            self._open[entry_id] = row
        self.end(entry_id, "UNKNOWN", error)

    def _close_locked(
        self, row: dict[str, Any], status: str, error: BaseException | None, now: int | None = None
    ) -> None:
        now = time.time_ns() if now is None else now
        duration = (now - row["_startedNs"]) // 1_000_000
        if duration < 0:  # the wall clock was set back
            duration = 0
        row["endTimestamp"] = now // 1_000_000
        row["durationMillis"] = duration
        row["status"] = status
        row["slow"] = 0 < self.slow_threshold_ms <= duration
        row["connectionHeld"] = 0 < self.hold_threshold_ms <= duration
        if error is not None:
            row["errorMessage"] = error_text(
                self._masker, error, exception_dialect(error, self._application)
            ) or self._masker.mask_text(type(error).__name__)

    def _evict_completed_locked(self, room: int) -> None:
        """Drop the oldest rows that ended until ``room`` are left, or only open ones."""
        entries = self._entries
        index = 0
        while index < len(entries) > room:
            row = entries[index]
            if row["endTimestamp"] is None:
                index += 1
                continue
            del entries[index]
            if self._unsettled:
                self._unsettled.pop(row["id"], None)
            self._evicted += 1

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._unsettled.clear()
            self._committing.clear()
            for row in self._open.values():
                row["_inBuffer"] = False
        self.changes.signal()

    def open_journal_events(self) -> tuple[dict[str, object], ...]:
        """Incomplete stubs for journal-eligible transactions still open at snapshot read time."""
        with self._lock:
            raw = tuple(
                cast("dict[str, object]", transaction_journal.incomplete_packet(row)[0])
                for row in self._open.values()
                if bool(row.get("_journal", True))
                and (row["_requestId"] is not None or row["_otelTraceId"] is not None)
            )
        if not raw:
            return ()
        mask_events = getattr(self.journal, "masked_events", None)
        if callable(mask_events):
            return cast("tuple[dict[str, object], ...]", mask_events(transaction_journal.SOURCE, raw))
        mask = self._masker.mask_text
        return tuple(
            {
                **event,
                "requestId": None if event["requestId"] is None else mask(str(event["requestId"])),
                "traceId": None if event["traceId"] is None else mask(str(event["traceId"])),
                "thread": mask(str(event["thread"])),
                "method": mask(str(event["method"])),
            }
            for event in raw
        )

    def set_recording(self, enabled: bool) -> None:
        if self.recording != enabled:
            self.recording = enabled
            self.changes.signal()

    def report(self) -> dict[str, Any]:
        """``TransactionReport``; an open transaction counts the statements it ran so far."""
        with self._lock:
            live = list(self._entries)
            rows = [dict(row) for row in live]
            total, evicted, evicted_open = self._total, self._evicted, self._evicted_open
        warnings = [] if self._sql_trace is not None else [NO_SQL_TRACE]
        present = {row["id"] for row in rows}
        for row, source in zip(rows, live, strict=True):
            if row["parentId"] not in present:
                row["parentId"] = None
            row["thread"] = self._masker.mask_name(row["thread"])
            if row["endTimestamp"] is None:
                row["sqlStatementCount"] = self._count_statements(row)
                if source["endTimestamp"] is not None:  # ended since: that count can hold a later transaction's
                    row["sqlStatementCount"] = source["sqlStatementCount"]
        if not warnings and any(row["sqlStatementCount"] is None for row in rows):
            warnings.append(UNKNOWN_COUNT)
        stats = _empty_stats()
        durations = [row["durationMillis"] for row in rows if row["endTimestamp"] is not None]
        stats.update(
            totalTransactions=len(rows),
            totalDurationMillis=sum(durations),
            maxDurationMillis=max(durations, default=0),
            avgDurationMillis=(sum(durations) / len(durations)) if durations else 0.0,
            slowTransactions=sum(row["slow"] for row in rows),
            connectionHeldTransactions=sum(row["connectionHeld"] for row in rows),
            committedCount=sum(row["status"] == "COMMITTED" for row in rows),
            rolledBackCount=sum(row["status"] == "ROLLED_BACK" for row in rows),
            unknownCount=sum(row["status"] == "UNKNOWN" for row in rows) + evicted_open,
            nestedCount=sum(row["parentId"] is not None for row in rows),
            evicted=evicted,
        )
        # Keep the report stable if an event ends a transaction while the DTO is being assembled.
        return {
            "available": True,
            "unavailableReason": None,
            "capturing": self.recording,
            "bufferSize": self.max_entries,
            "totalCaptured": total,
            "slowTransactionThresholdMillis": self.slow_threshold_ms,
            "connectionHoldThresholdMillis": self.hold_threshold_ms,
            "stats": stats,
            "entries": [shown(row, ENTRY_KEYS) for row in reversed(rows)],
            "warnings": warnings,
        }


def _enabled(ctx: SharpitContext) -> TransactionRecorder | None:
    capture, settings = ctx.capture, ctx.settings
    recorder = capture.transactions
    if (
        isinstance(recorder, TransactionRecorder)
        and settings.transactions_enabled
        and settings.panels["transactions"].enabled
        and SOURCE not in getattr(capture, "suspended_sources", ())
        and (recorder.recording or recorder.journal.accepts(transaction_journal.SOURCE))
    ):
        return recorder
    return None


_UNSET = object()


def _targets(conn: Any, info: Any = _UNSET) -> list[SharpitContext]:
    if INTERNAL.get():
        return []
    req_info = REQUEST.get() if info is _UNSET else info
    if req_info is not None:
        wanted = req_info.context_id
        return [ctx for ref in _context_refs if (ctx := ref()) is not None and ctx.context_id == wanted]
    engine = getattr(conn, "engine", None)
    refs = _context_refs  # read once: an application attached between the two scans would leave the row with no owner
    held = [
        ctx
        for ref in refs
        if (ctx := ref()) is not None
        and (registry := ctx.capture.engine_registry) is not None
        and registry.holds(engine)
    ]
    if held:
        return held
    contexts = [ctx for ref in refs if (ctx := ref()) is not None]
    fallback: list[SharpitContext] = []
    try:
        fallback = dispatch._targets(engine)  # pyright: ignore[reportPrivateUsage]  # SQL Trace fallback for unregistered engines
    except Exception as exc:  # noqa: BLE001 - transaction listeners must not affect the host
        dispatch.routing_failed(exc)
    # a context whose transactions hook is suspended (low-footprint) is out of every fallback
    fallback = [ctx for ctx in fallback if SOURCE not in getattr(ctx.capture, "suspended_sources", ())]
    return fallback or (contexts if len(contexts) == 1 else [])


def _connection_id(conn: Any) -> str | None:
    try:
        return hex(id(conn.connection.dbapi_connection))
    except Exception:  # noqa: BLE001 - invalidated connection
        return None


# conn.info outlives a context on a pooled connection, so it holds recorders weakly, never a context.
Tracked = tuple["weakref.ref[TransactionRecorder]", int]
PENDING_COMMIT = "sharpit_tx_pending_commit"
LAST_ERROR = "sharpit_tx_error"
SAVEPOINTS = "sharpit_tx_savepoints"


def _stack(info: dict[str, Any]) -> list[Tracked]:
    return info.setdefault("sharpit_tx", [])


def _savepoints(info: dict[str, Any]) -> list[tuple[str | None, list[Tracked]]]:
    """Open savepoints, innermost last; one frame per savepoint event, empty when nothing was recorded."""
    return info.setdefault(SAVEPOINTS, [])


def _close(
    items: list[Tracked],
    status: str,
    error: BaseException | None = None,
    settle: bool | None = None,
) -> None:
    should_settle = status == "COMMITTED" if settle is None else settle
    for ref, entry_id in items:
        recorder = ref()
        if recorder is not None:
            try:
                recorder.end(entry_id, status, error, settle=should_settle)
            except Exception as exc:  # noqa: BLE001 - never alter the application's transaction
                dispatch.routing_failed(exc)


def _settle(info: dict[str, Any], error: BaseException | None = None) -> None:
    for ref, entry_id in info.pop(PENDING_COMMIT, ()):
        recorder = ref()
        if recorder is not None:
            recorder.settle(entry_id, error)


def _is_autocommit(conn: Any) -> bool:
    """Detect SQLAlchemy AUTOCOMMIT mode defensively (D-auto); never crash on dialect drift."""
    try:
        opt: object = conn.get_execution_options().get("isolation_level")
        if opt is None:
            opt = getattr(conn.dialect, "_on_connect_isolation_level", None)
        return opt == "AUTOCOMMIT"
    except Exception:  # noqa: BLE001 - never affect the application's transaction
        return False


def _begin(  # NOSONAR - per-transaction hot path with a budget; a split adds a call per begin
    conn: Any,
    parent_ids: dict[int, int] | None = None,
    *,
    savepoint: bool = False,
    conn_info: dict[str, Any] | None = None,
) -> None:
    resolved_info = conn.info if conn_info is None else conn_info  # a property chain: one read per listener
    stack: list[Tracked] = resolved_info.setdefault("sharpit_tx", [])
    if parent_ids is None:
        if stack:
            _close(stack, "UNKNOWN")
            stack.clear()
        if SAVEPOINTS in resolved_info:
            resolved_info[SAVEPOINTS].clear()
        if LAST_ERROR in resolved_info:
            del resolved_info[LAST_ERROR]
    req_info = REQUEST.get()
    targets = [(ctx, recorder) for ctx in _targets(conn, req_info) if (recorder := _enabled(ctx)) is not None]
    if not targets:
        return
    otel_trace_id = otel.current_trace_id()
    journal_offer = not _is_autocommit(conn)
    thread_name = threading.current_thread().name
    sampled = req_info is None or req_info.sampled or req_info.call_returned
    for ctx, recorder in targets:
        recording = recorder.recording
        if not recording and not journal_offer:
            continue
        try:
            parent = parent_ids.get(id(recorder)) if parent_ids else None
            method = call_site(None) if ctx.settings.sql_trace_capture_call_site else "unknown"
            request_id = req_info.id if req_info is not None and req_info.context_id == ctx.context_id else None
            entry_id = recorder.begin(
                parent=parent,
                method=method or "unknown",
                thread=thread_name,
                trace_id=request_id,
                connection_id=_connection_id(conn),  # of a paused panel too: it can be resumed before the row is there
                request_id=request_id,
                otel_trace_id=otel_trace_id,
                savepoint=savepoint,
                journal_offer=journal_offer,
                journal_accepts=None if recording else True,
                sampled=sampled,
            )
            if entry_id >= 0:
                stack.append((recorder.ref, entry_id))
        except Exception as exc:  # noqa: BLE001 - never alter the application's transaction
            dispatch._context_failed(ctx, exc)  # pyright: ignore[reportPrivateUsage]


def _record_last_error(info: dict[str, Any], error: BaseException | None) -> None:
    if error is not None:
        info[LAST_ERROR] = (len(_savepoints(info)), error)


def _pop_last_error(info: dict[str, Any], min_depth: int = 0) -> BaseException | None:
    entry = cast("tuple[int, BaseException] | None", info.get(LAST_ERROR))  # only _record_last_error writes it
    if entry is None or entry[0] < min_depth:
        return None
    info.pop(LAST_ERROR, None)
    return entry[1]


def _end(info: dict[str, Any], status: str, orm_session: bool | None = None) -> list[Tracked]:
    """End every open row of the connection; the rows it ended."""
    closing: list[Tracked] = info.get("sharpit_tx", ())
    info["sharpit_tx"] = []
    if SAVEPOINTS in info:
        info[SAVEPOINTS].clear()
    error = _pop_last_error(info) if LAST_ERROR in info else None
    if status != "ROLLED_BACK":
        error = None
    for ref, entry_id in closing:  # ``_close`` in place: it is one call per transaction
        if (recorder := ref()) is not None:
            try:
                recorder.end(entry_id, status, error, status == "COMMITTED", True, orm_session)
            except Exception as exc:  # noqa: BLE001 - never alter the application's transaction
                dispatch.routing_failed(exc)
    return closing


def _end_savepoint(conn_info: dict[str, Any], name: str, status: str) -> None:
    stack = _stack(conn_info)
    savepoints = _savepoints(conn_info)
    names = [frame_name for frame_name, _ in savepoints]
    # SQLAlchemy emits savepoint(name=None) before generating its sa_savepoint_N name: match the innermost unnamed.
    key = name if name in names else None
    if key not in names:
        return
    depth = len(names) - 1 - names[::-1].index(key)
    tracked = {id(item) for _, frame in savepoints[depth:] for item in frame}  # inner savepoints end with their outer
    del savepoints[depth:]
    closing = [item for item in stack if id(item) in tracked]
    stack[:] = [item for item in stack if id(item) not in tracked]
    error = _pop_last_error(conn_info, min_depth=depth + 1)
    _close(closing, status, error=error if status == "ROLLED_BACK" else None, settle=False)


def tx_begin(conn: Any) -> None:
    try:
        conn_info = conn.info
        _settle(conn_info)
        _begin(conn, conn_info=conn_info)
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


def tx_commit(conn: Any) -> None:
    try:
        info = conn.info  # a property chain: one read per listener
        info[PENDING_COMMIT] = _end(info, "COMMITTED", used_by_session(conn))
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


def tx_rollback(conn: Any) -> None:
    try:
        conn_info = conn.info
        _settle(conn_info)
        _end(conn_info, "ROLLED_BACK", used_by_session(conn))
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


def _fail_entries(items: list[Tracked], error: BaseException | None) -> None:
    for ref, entry_id in items:
        recorder = ref()
        if recorder is not None:
            try:
                recorder.fail_begin(entry_id, error)
            except Exception as exc:  # noqa: BLE001 - never alter the application's transaction
                dispatch.routing_failed(exc)


def _fail_begin_stack(info: dict[str, Any], error: BaseException | None) -> None:
    stack = _stack(info)
    if not stack:
        return
    closing, stack[:] = stack[:], []
    _savepoints(info).clear()
    info.pop(LAST_ERROR, None)
    _fail_entries(closing, error)


def _fail_savepoint(info: dict[str, Any], error: BaseException | None) -> None:
    savepoints = _savepoints(info)
    if not savepoints:
        return
    _, frame = savepoints.pop()
    if not frame:
        return
    stack = _stack(info)
    tracked = {id(item) for item in frame}
    stack[:] = [item for item in stack if id(item) not in tracked]
    _fail_entries(frame, error)


def tx_handle_error(exception_context: Any) -> None:
    try:
        conn = exception_context.connection
        if conn is None:
            return
        error = exception_context.sqlalchemy_exception or exception_context.original_exception
        stmt = exception_context.statement
        info = conn.info
        if stmt is not None:
            if isinstance(stmt, str) and stmt.lstrip().upper().startswith("SAVEPOINT"):
                _fail_savepoint(info, error)
            elif info.get("sharpit_tx"):
                _record_last_error(info, error)
            return
        if PENDING_COMMIT in info:
            # Only an error raised while the committing transaction is still active is the DBAPI commit failing.
            _settle(info, error if conn.in_transaction() else None)
            return
        in_tx = getattr(conn, "in_transaction", None)
        if not (callable(in_tx) and in_tx()):
            _fail_begin_stack(info, error)
        elif info.get("sharpit_tx"):
            _record_last_error(info, error)
    except Exception as exc:  # noqa: BLE001 - never affect the application's transaction
        dispatch.routing_failed(exc)


def tx_checkin(_dbapi_connection: Any, connection_record: Any) -> None:
    """The connection went back to the pool, so its last commit has returned."""
    try:
        if connection_record is not None:
            _settle(connection_record.info)
            connection_record.info.pop(LAST_ERROR, None)
    except Exception as exc:  # noqa: BLE001 - never affect the pool
        dispatch.routing_failed(exc)


def tx_savepoint(conn: Any, name: str | None) -> None:
    try:
        conn_info = conn.info
        stack = _stack(conn_info)
        parents = {id(recorder): entry_id for ref, entry_id in stack if (recorder := ref()) is not None}
        before = len(stack)
        _begin(conn, parents, savepoint=True, conn_info=conn_info)
        _savepoints(conn_info).append((name, stack[before:]))
    except Exception as exc:  # noqa: BLE001 - never affect the application's transaction
        dispatch.routing_failed(exc)


def tx_rollback_savepoint(conn: Any, name: str, context: object) -> None:
    try:
        _end_savepoint(conn.info, name, "ROLLED_BACK")
    except Exception as exc:  # noqa: BLE001 - never affect the application's transaction
        dispatch.routing_failed(exc)


def tx_release_savepoint(conn: Any, name: str, context: object) -> None:
    try:
        _end_savepoint(conn.info, name, "COMMITTED")
    except Exception as exc:  # noqa: BLE001 - never affect the application's transaction
        dispatch.routing_failed(exc)


CONNECTION_CALLBACKS: dict[str, Callable[..., None]] = {
    "begin": tx_begin,
    "commit": tx_commit,
    "rollback": tx_rollback,
    "savepoint": tx_savepoint,
    "rollback_savepoint": tx_rollback_savepoint,
    "release_savepoint": tx_release_savepoint,
    "handle_error": tx_handle_error,
}
_attach_lock = threading.Lock()
_attach_count = 0
_attach_removers: list[Callable[[], None]] = []
SOURCE = "transactions"  # the capture registry entry's name, and its mark in ``CaptureState.suspended_sources``
_contexts_lock = threading.Lock()
_contexts: weakref.WeakValueDictionary[str, SharpitContext] = weakref.WeakValueDictionary()
_context_attachments: dict[str, int] = {}  # live attachments per context id: one remove() must not unroute the rest
_context_refs: tuple[weakref.ref[SharpitContext], ...] = ()


def _refresh_context_refs() -> None:
    """Swap the immutable context-ref snapshot under ``_contexts_lock`` so ``_targets`` reads lock-free."""
    global _context_refs  # noqa: PLW0603
    _context_refs = tuple(_contexts.valuerefs())


def clear_contexts() -> None:
    with _contexts_lock:
        _contexts.clear()
        _context_attachments.clear()
        _refresh_context_refs()


def following(ctx: SharpitContext) -> bool:
    """Whether the transaction listeners run for ``ctx``: ``transaction`` journal events can be produced."""
    if not isinstance(ctx.capture.transactions, TransactionRecorder):
        return False
    if SOURCE in getattr(ctx.capture, "suspended_sources", ()):
        return False
    sa = sqla.sqlalchemy_module()
    if sa is None:
        return False
    with _contexts_lock:
        if ctx.context_id not in _contexts:
            return False
    return all(sa.event.contains(sa.engine.Engine, ev, fn) for ev, fn in CONNECTION_CALLBACKS.items())


def _release_attachment() -> None:
    global _attach_count  # noqa: PLW0603
    with _attach_lock:
        _attach_count -= 1
        if _attach_count == 0:
            while _attach_removers:
                _attach_removers.pop()()


def _listen() -> list[Callable[[], None]] | None:
    """Every class listener's remover, or ``None`` (nothing left attached) while SQLAlchemy is not imported."""
    removers: list[Callable[[], None]] = []
    for event, callback in CONNECTION_CALLBACKS.items():
        remover = sqla.add_connection_listener(cast(Any, event), callback)
        if remover is None:
            for attached in reversed(removers):
                attached()
            return None
        removers.append(remover)
    checkin = add_pool_listener("checkin", tx_checkin)
    return [*removers, checkin] if checkin is not None else removers


def attach(ctx: SharpitContext | None = None) -> Callable[[], None] | None:
    """Attach the shared class listeners once and return a per-context reference-counted remover."""
    global _attach_count, _attach_removers  # noqa: PLW0603
    with _attach_lock:
        if _attach_count == 0:
            removers = _listen()
            if removers is None:
                return None
            _attach_removers = removers
        _attach_count += 1
    if ctx is not None:
        with _contexts_lock:
            _contexts[ctx.context_id] = ctx
            _context_attachments[ctx.context_id] = _context_attachments.get(ctx.context_id, 0) + 1
            _refresh_context_refs()

    released = False

    def remove() -> None:
        nonlocal released
        with _attach_lock:
            if released:
                return
            released = True
        _release_attachment()
        if ctx is not None:
            with _contexts_lock:
                left = _context_attachments.pop(ctx.context_id, 1) - 1
                if left > 0:
                    _context_attachments[ctx.context_id] = left
                else:
                    _contexts.pop(ctx.context_id, None)
                    _refresh_context_refs()

    return remove
