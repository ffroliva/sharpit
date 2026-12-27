"""The ``orm`` source on SQLAlchemy's session events (BootUI ``BootUiHibernateSessionListener``, ``OrmSessionEvents``).

One listener on the ``Session`` class sees every session: subclasses, ``sessionmaker``, ``scoped_session``, and the sync
session of an ``AsyncSession``, made before or after the listener.

SQLAlchemy reports no end of a session: a ``close()`` after a commit fires nothing. A session thus has one meter per
request, published when the request ends; outside a request, one per outermost transaction, published when that ends.
So a session that two requests share is never mixed, and one that is never closed leaves nothing behind: its state is in
its own ``info``, and a meter is held only by the request it belongs to or by that state.

A flush is measured from ``before_flush`` to the ``after_transaction_end`` of the flush's own transaction, which also
fires when the flush raises (``after_flush_postexec`` does not). ``before_flush`` also fires for a flush that then finds
nothing to do and opens no transaction: that measurement is dropped. A session with no pending change fires nothing at
all, so, unlike Hibernate's, a check that found nothing to flush has no time here.

shortcut: listeners attach only once ``sqlalchemy.orm`` is imported, looked up when a context is added; an application
that first imports it inside a request records no ``orm`` event (reported as not armed). Look it up again when an engine
connects if that matters.
"""

# pyright: reportPrivateUsage=false
# the listeners read the caller's frames and one private map of the transaction, each with a fallback

from __future__ import annotations

import sys
import time
import weakref
from types import FrameType
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.capture.orm_journal import SOURCE, FlushKind, FlushWindow, SessionMeter
from sharpit.engine.sources import dispatch  # the module, not its names: dispatch imports this package

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

INFO_KEY = "sharpit_orm"  # a session's ``SessionState`` in its ``info``
OWNER = "_sharpit_orm"  # the same on the ``Connection`` it executes on: the statement listener reads it
MAX_FRAMES = 14
_KINDS = {"_autoflush": FlushKind.AUTO, "_prepare_impl": FlushKind.COMMIT}
_gaps = 0  # how often the listeners were removed: a meter that spans a gap missed events


class SessionState:
    """What sharpit keeps of one session. It holds neither the session nor its connections."""

    __slots__ = ("connections", "flush", "gaps", "meter")

    def __init__(self) -> None:
        self.connections: list[weakref.ref[Any]] = []  # those marked with ``OWNER``, until the transaction ends
        self.flush: tuple[FlushWindow, weakref.ref[Any]] | None = None  # the open one, and its flush context
        self.meter: SessionMeter | None = None  # of the work outside a request
        self.gaps = _gaps


def _state(session: Any) -> SessionState:
    state = session.info.get(INFO_KEY)
    if state is None or state.gaps != _gaps:
        state = session.info[INFO_KEY] = SessionState()
    return state


def _meter(state: SessionState) -> SessionMeter | None:
    """The meter of the session's work now; ``None`` for sharpit's own work and a request that is not sampled."""
    if INTERNAL.get():
        return None
    info = REQUEST.get()
    if info is not None and not info.call_returned:
        if not info.sampled:
            return None
        meter = info.orm_sessions.get(state)
        if meter is None:
            meter = info.orm_sessions[state] = SessionMeter(info.id)
        return meter
    request_id = None if info is None else info.id
    if state.meter is None or state.meter.request_id != request_id:
        _publish_outside(state)
        state.meter = SessionMeter(request_id)
    return state.meter


def _flush_kind(frame: FrameType | None) -> FlushKind:
    """Who called ``Session.flush``: SQLAlchemy before a query, a commit, or anybody else."""
    flushing = False
    for _ in range(MAX_FRAMES):
        if frame is None:  # an async session's flush runs in a greenlet: its stack ends here
            break
        name = frame.f_code.co_name
        if name in _KINDS and frame.f_globals.get("__name__") == "sqlalchemy.orm.session":
            return _KINDS[name]
        if name == "flush":  # ``Session.flush``, and a subclass's or a ``scoped_session``'s around it
            flushing = True
        elif flushing:
            break
        frame = frame.f_back
    return FlushKind.EXPLICIT


def before_flush(session: Any, flush_context: Any, instances: Any) -> None:
    del instances
    try:
        state = _state(session)
        state.flush = None  # one left open found nothing to do
        meter = _meter(state)
        if meter is None:
            return
        meter.dirty += len(session.dirty)
        state.flush = FlushWindow(meter, _flush_kind(sys._getframe(1))), weakref.ref(flush_context)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's flush
        dispatch.routing_failed(exc)


def after_begin(session: Any, transaction: Any, connection: Any) -> None:
    """The session's transaction got ``connection``: its statements are the session's until the transaction ends."""
    try:
        state = _state(session)
        if getattr(connection, OWNER, None) is not state:
            setattr(connection, OWNER, state)
            state.connections.append(weakref.ref(connection))
        meter = _meter(state)
        # a savepoint uses the connection its parent has, and a session bound to a ``Connection`` acquires none
        if meter is not None and not transaction.nested and _acquired(transaction, connection):
            meter.acquisitions += 1
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's transaction
        dispatch.routing_failed(exc)


def _acquired(transaction: Any, connection: Any) -> bool:
    entry = getattr(transaction, "_connections", {}).get(connection)
    return entry is None or bool(entry[-1])  # its last field: the session closes this connection itself


def before_commit(session: Any) -> None:
    try:
        state = session.info.get(INFO_KEY)
        if state is not None and (meter := _meter(state)) is not None:
            meter.sample(len(session.identity_map))
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's commit
        dispatch.routing_failed(exc)


def after_transaction_end(session: Any, transaction: Any) -> None:
    ended_ns = time.perf_counter_ns()  # first, so a flush ends before the bookkeeping below
    try:
        state: SessionState | None = session.info.get(INFO_KEY)
        if state is None:
            return
        if state.flush is not None:
            window, context = state.flush
            if getattr(context(), "transaction", None) is transaction:
                state.flush = None
                window.meter.flush_ended(window, ended_ns, len(session.identity_map))
        if transaction.parent is None:
            _publish_outside(state)
            for ref in state.connections:
                connection = ref()
                if connection is not None and getattr(connection, OWNER, None) is state:
                    delattr(connection, OWNER)
            state.connections.clear()
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's transaction
        dispatch.routing_failed(exc)


def statement(state: SessionState, nanos: int, context: Any) -> None:
    """A statement ran on a connection of the session (the statement listener calls this)."""
    try:  # its own guard: a failure here never loses the statement's own row
        meter = _meter(state)
        if meter is not None:
            meter.statement(nanos, _wrote(context))
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's query
        dispatch.routing_failed(exc)


def _wrote(context: Any) -> bool | None:
    """Whether the statement is an INSERT, UPDATE, DELETE or DDL construct. Null: raw text, or a CTE that may write."""
    if context is None:
        return None
    if context.isinsert or context.isupdate or context.isdelete or context.isddl:
        return True
    compiled = context.compiled
    return None if compiled is None or context.is_text or getattr(compiled, "ctes", None) else False


def _publish_outside(state: SessionState) -> None:
    """Offer the work done outside a request, to the contexts whose engine it ran on."""
    meter, state.meter = state.meter, None
    if meter is None or state.gaps != _gaps:
        return
    connection = next((c for ref in state.connections if (c := ref()) is not None), None)
    event = None if connection is None else meter.event()
    if connection is not None and event is not None:
        for ctx in dispatch.connection_targets(connection.engine.pool, SOURCE):
            _offer(ctx, event)


def request_ended(ctx: SharpitContext, info: RequestInfo) -> None:
    """Offer one event for each session that worked for the request."""
    sessions, info.orm_sessions = info.orm_sessions, {}
    # another install keeps the shared listeners attached: a suspended or uninstalled capture still takes nothing
    if "sqlalchemy" in ctx.capture.suspended_sources or not dispatch.routes_context(ctx):
        return
    for state, meter in list(sessions.items()):
        event = meter.event()
        if event is not None and state.gaps == _gaps:
            _offer(ctx, event)


def _offer(ctx: SharpitContext, event: dict[str, object]) -> None:
    journal = ctx.capture.journal
    if journal is not None and journal.accepts(SOURCE):
        journal.offer(event)


_LISTENERS = {
    "before_flush": before_flush,
    "after_begin": after_begin,
    "before_commit": before_commit,
    "after_transaction_end": after_transaction_end,
}


def attached(sa: Any) -> bool:
    """Whether every listener is on the ``Session`` class."""
    orm = sys.modules.get("sqlalchemy.orm")
    return orm is not None and all(sa.event.contains(orm.Session, name, fn) for name, fn in _LISTENERS.items())


def sync(sa: Any, wanted: bool) -> None:
    """Listen while a context records the source, remove once none does (the caller holds the package's lock)."""
    global _gaps  # noqa: PLW0603 - written under the lock, read lock-free
    orm = sys.modules.get("sqlalchemy.orm")
    if orm is None:
        return
    for name, fn in _LISTENERS.items():
        present = sa.event.contains(orm.Session, name, fn)
        if wanted and not present:
            sa.event.listen(orm.Session, name, fn)
        elif present and not wanted:
            sa.event.remove(orm.Session, name, fn)
            _gaps += 1
