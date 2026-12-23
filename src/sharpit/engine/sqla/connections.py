"""W5a P-connection: one ``connection`` journal event per logical connection the application releases.

BootUI ``SqlTraceRecorder.checkoutConnection`` / ``releaseConnection`` and ``ConnectionPayload`` on SQLAlchemy's pool
events: ``checkout`` starts following the connection, ``checkin`` (the application gave it back) offers the event.

Deviations from BootUI: ``waitNanos`` is always 0, which BootUI's readers take as "no wait" (``RouteTimeBreakdown``
and ``JournalAggregates`` add it up): the ``checkout`` event fires after the pool handed the connection over and no
event marks when the request for it began, so a wait is never invented. The event is offered with the correlation
current at checkout, on whichever thread releases it, as BootUI's ``ConnectionCheckout`` does.

shortcut: the state sits in one slot of the pool record's ``info``. A pool that hands one record to several concurrent
checkouts (StaticPool, SingletonThreadPool: sqlite in memory) therefore journals one event for the overlapping
checkouts, the last one's; upgrade to a state keyed per fairy if such a pool needs one event per checkout.
Deviation: BootUI's ``ConnectionCheckout.statementExecuted`` counts ``statements`` per execute; counting per statement
here would cost the SQL listener a fairy ``__dict__`` read and write (+1.5 us paired), so the count is derived at
checkin instead, exact or -1 (unknown; BootUI defines -1 as unknown only for ``checkoutNanos``). It comes only from the
SQL Trace rows recorded since the checkout, which carry the connection, while the ring still holds them all. A count is
-1 when there is no SQL Trace recorder, when the rows left the ring, or when the panel was paused (BootUI keeps
counting then): the journal's ``sql`` events carry no connection, so they never stand in for the rows.
shortcut: with no ``sql`` journal source the SQL Trace count is not cross-checked, so a panel paused for part of
a checkout undercounts it; upgrade with a pause generation on the recorder if that case needs to be exact.
shortcut: a connection that is invalidated before its release (``checkin`` then gets no DBAPI connection) offers no
event, since a checkout that failed after our listener looks the same; upgrade with a per-checkout flag.
shortcut: a connection detached from the pool (``Connection.detach()``, or an async one collected without close) fires
``detach`` and never ``checkin``, so its lease ends and it offers no event; a state left by a listener gap is popped
only at the next checkout made while the listener is on. Upgrade if a re-armed listener (``suspend_hook`` then resume)
must not misattribute a release.

A failed connect (BootUI ``failConnectionCheckout``, ``ConnectionFailurePayload``) is a ``connection`` event with
``failed`` set and no hold: the exception's class and SQLState, never its message. ``waitNanos`` is null, since no
event marks when the attempt began, and BootUI's ``startNanos`` is absent for the same reason. ``handle_error`` reports
only an error of the dialect's DBAPI ``Error`` class raised while ``Engine.connect()`` connects. A pool timeout, any
error of ``Engine.raw_connection()``, and a connect error of another class fire no event, so they are not recorded
here. A connection refused to asyncpg is of another class (an ``OSError``), and so are asyncpg's own connect errors on
SQLAlchemy 2.0.38, which does not translate them as 2.1.6 does, and a non-DBAPI error of a custom ``creator``.
"""

# pyright: reportPrivateUsage=false
# the pool's fairy keeps its pool in ``_pool``; the record's ``info`` dict is SQLAlchemy's per-connection scratch

from __future__ import annotations

import threading
import time
import weakref
from typing import TYPE_CHECKING, Any

from sharpit.engine import otel
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.capture.journal import SCALAR_BYTES
from sharpit.engine.sources import dispatch  # the module, not its names: dispatch imports this package
from sharpit.engine.sqla import leases
from sharpit.engine.sqla import listeners as _listeners  # the module: listeners imports this one
from sharpit.engine.sqltext import sql_state

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

CHECKOUT_KEY = "sharpit_connection"
SOURCE = "connection"
UNKNOWN_STATEMENTS = -1  # an unknown count; BootUI defines -1 only for ``checkoutNanos``: see the module note
_KEYS = (
    "source", "epochMillis", "durationNanos", "traceId", "thread", "requestId", "failedOrSlow", "dataSource",
    "waitNanos", "statements", "checkoutNanos", "poolNumber",
)  # fmt: skip
# every key's length, the source's text and the seven numbers: what the journal's ``_flat`` charges for each event
_EVENT_BYTES = sum(map(len, _KEYS)) + len(SOURCE) + 7 * SCALAR_BYTES
_MAX_CLASS_LENGTH = 256


class Checkout:
    """One connection from checkout to release."""

    __slots__ = (
        "connection_id", "contexts", "cursors", "epoch_ms", "marks", "obtained_ns", "proxy", "request_id", "thread",
        "trace_id", "tracked",
    )  # fmt: skip

    def __init__(
        self, contexts: list[SharpitContext], marks: leases.PoolMarks, request: RequestInfo | None, connection_id: int
    ) -> None:
        self.contexts = [weakref.ref(c) for c in contexts]  # a leaked connection must not keep an install alive
        self.cursors = _cursors(contexts)
        self.marks = marks
        self.connection_id = connection_id  # tells this lease from the record's next one
        self.proxy: weakref.ref[Any] | None = None  # set, with ``tracked``, by ``leases.track``
        self.tracked = True
        self.request_id = None if request is None else request.id  # not the request: a record's info outlives it
        self.epoch_ms = time.time_ns() // 1_000_000
        self.thread = threading.current_thread().name
        self.trace_id = otel.current_trace_id()
        self.obtained_ns = time.perf_counter_ns()  # last, so the clock starts after the bookkeeping above


def _cursors(targets: list[SharpitContext]) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for ctx in targets:
        journal = ctx.capture.journal
        recorder = ctx.capture.sql_trace
        if journal is not None and recorder is not None and journal.accepts(SOURCE):
            out[ctx.context_id] = (recorder.checkout_cursor(), journal.sql_cursor())
    return out


def _count_statements(ctx: SharpitContext, state: Checkout, connection_id: str | None) -> int:
    cursor = state.cursors.get(ctx.context_id)
    recorder = ctx.capture.sql_trace
    journal = ctx.capture.journal
    if cursor is None or recorder is None or journal is None:
        return UNKNOWN_STATEMENTS
    start_total, start_sql_accepted = cursor
    # fewer rows than journal ``sql`` events since the checkout: the panel was paused, so the rows would undercount
    if journal.accepts("sql") and journal.sql_cursor() - start_sql_accepted != recorder.checkout_cursor() - start_total:
        return UNKNOWN_STATEMENTS
    count = recorder.count_for_connection(connection_id, start_total)
    return UNKNOWN_STATEMENTS if count is None else count


def checkout(dbapi_connection: Any, record: Any, proxy: Any) -> None:
    """Start following the connection just obtained, when a journal that records the source will take it."""
    try:
        info = record.info
        stale: Checkout | None = info.pop(CHECKOUT_KEY, None)
        if stale is not None:  # left by a checkout whose checkin listener was gone: not ours
            leases.release(stale, None)
        pool = getattr(proxy, "_pool", None)
        marks: leases.PoolMarks | None = info.get(leases.MARKS_KEY)
        if marks is None:
            marks = info[leases.MARKS_KEY] = leases.marks_of(pool)
        marks.sample()  # before the next line: sharpit's own reads take a slot too
        if INTERNAL.get():
            return
        targets = dispatch.connection_targets(pool, SOURCE)
        if targets:  # a source the journal does not record follows nothing and counts nothing, as BootUI's
            state = info[CHECKOUT_KEY] = Checkout(targets, marks, REQUEST.get(), id(dbapi_connection))
            leases.track(state, proxy)
            if not marks.names:  # learned now: the pool can be replaced before its first release
                for ctx in targets:
                    marks.name_for(ctx)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's checkout
        dispatch.routing_failed(exc)


def checkin(dbapi_connection: Any, record: Any) -> None:
    """The application released the connection: offer its event once (a second checkin finds no state)."""
    try:
        released_ns = time.perf_counter_ns()  # first, so the hold ends before the bookkeeping below
        info = record.info
        marks: leases.PoolMarks | None = info.get(leases.MARKS_KEY)
        if marks is not None:
            marks.sample()  # the slot still counts as taken here
        state: Checkout | None = info.pop(CHECKOUT_KEY, None)
        if state is None:
            return
        leases.release(state, marks)
        if dbapi_connection is None:
            return  # an invalidated record: includes a checkout that failed after our listener, never the app's
        held = max(0, released_ns - state.obtained_ns)
        connection_id = hex(id(dbapi_connection))
        for ref in state.contexts:
            ctx = ref()
            if ctx is not None:
                _offer(ctx, state, held, connection_id)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's release
        dispatch.routing_failed(exc)


def detach(dbapi_connection: Any, record: Any) -> None:
    """The connection left its pool: by ``Connection.detach()``, or an async one was collected without close.

    SQLAlchemy returns the record to the pool before it fires this event, so another caller can already have taken it:
    its ``info`` may be cleared, or hold that caller's lease. The lease is matched by its connection, and the record is
    only read: its next checkout clears the ``info`` first."""
    try:
        connection_id = id(dbapi_connection)
        state: Checkout | None = record.info.get(CHECKOUT_KEY)
        if state is None or state.connection_id != connection_id:
            # shortcut: a lease past the tracking cap is not found here; index leases by connection if that matters
            state = leases.of_connection(connection_id)
        marks: leases.PoolMarks | None = record.info.get(leases.MARKS_KEY)
        if marks is None and state is not None:
            marks = state.marks
        if marks is not None:
            marks.unproven = leases.DETACHED
        if state is not None:
            leases.release(state, marks)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's detach
        dispatch.routing_failed(exc)


def failed(exception_context: Any) -> None:
    """A connect failed, so the application got no connection: offer the failure (``handle_error`` calls this)."""
    engine = exception_context.engine
    if engine is None or exception_context.is_pre_ping:  # a failed pre-ping reconnects: the checkout goes on
        return
    marks = leases.marks_of(engine.pool)
    marks.unproven = leases.CONNECT_FAILED  # its slot came back without a ``checkin``
    targets = dispatch.connection_targets(engine.pool, SOURCE)
    for ctx in targets:
        marks.name_for(ctx)  # also for sharpit's own read: the pool can be replaced before anybody asks for its name
    if INTERNAL.get():
        return
    error = exception_context.sqlalchemy_exception or exception_context.original_exception
    for ctx in targets:
        if _listeners.routes_statements(ctx):
            _offer_failure(ctx, engine.pool, error)


def _offer_failure(ctx: SharpitContext, pool: object, error: BaseException) -> None:
    journal = ctx.capture.journal
    request = REQUEST.get()
    if journal is None:
        return
    marks = leases.marks_of(pool)
    journal.offer_flat(
        {
            "source": SOURCE,
            "epochMillis": time.time_ns() // 1_000_000,
            "durationNanos": 0,  # no connection was held
            "traceId": otel.current_trace_id(),
            "thread": threading.current_thread().name,
            "requestId": None if request is None else request.id,
            "failedOrSlow": True,
            "dataSource": marks.name_for(ctx),
            "poolNumber": marks.number,
            "waitNanos": None,
            "failed": True,
            "exceptionClass": _class_name(error),
            "sqlState": sql_state(error),
        }
    )


def _class_name(error: BaseException) -> str:
    kind = type(error)
    return f"{kind.__module__}.{kind.__qualname__}"[:_MAX_CLASS_LENGTH]


def _offer(ctx: SharpitContext, state: Checkout, held: int, connection_id: str) -> None:
    journal = ctx.capture.journal
    recorder = ctx.capture.sql_trace
    # another install keeps the shared listeners attached: a suspended or uninstalled capture still takes nothing
    if journal is None or recorder is None or not _listeners.routes_statements(ctx):
        return
    try:  # the event is built inside the guard: a failure loses this event, never the host's release
        slow = recorder.slow_held(held)
        name = state.marks.name_for(ctx)
        size = _EVENT_BYTES + len(state.thread)
        for text in (state.trace_id, state.request_id, name):
            size += SCALAR_BYTES if text is None else len(text)
        journal.offer_flat(
            {
                "source": SOURCE,
                "epochMillis": state.epoch_ms,
                "durationNanos": held,
                "traceId": state.trace_id,
                "thread": state.thread,
                "requestId": state.request_id,  # checkout routed to its own request's context only
                "failedOrSlow": slow,
                "dataSource": name,
                "waitNanos": 0,
                "statements": _count_statements(ctx, state, connection_id),
                "checkoutNanos": state.obtained_ns,
                "poolNumber": state.marks.number,  # a data source name can have had several pools
            },
            size,
            started=state.epoch_ms if state.request_id is not None or state.trace_id is not None else 0,
            flagged=slow,
        )
    except Exception as exc:  # noqa: BLE001
        dispatch._context_failed(ctx, exc, "connection journal")
