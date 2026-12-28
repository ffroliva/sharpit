"""The ``orm`` source on SQLAlchemy's session events (BootUI ``BootUiHibernateSessionListener``, ``OrmSessionEvents``).

One listener on the ``Session`` class sees every session: subclasses, ``sessionmaker``, ``scoped_session``, and the sync
session of an ``AsyncSession``, made before or after the listener.

SQLAlchemy reports no end of a session: a ``close()`` after a commit fires nothing. A session thus has one meter per
request, published when the request ends, or, in a request that stays open, once the session is gone and the next one
starts; outside a request, one per outermost transaction, published when that ends. So a session that two requests share
is never mixed, and one that is never closed leaves nothing behind: its state is in a weak map, and a meter is held only
by the request it belongs to or by that state. A request keeps at most ``MAX_SESSIONS`` meters; the sessions beyond them
are counted in the journal's ``dropped``.

A statement belongs to the one session whose open transaction uses its connection. Where that is not known, for two
sessions on one ``Connection``, a transaction or a request that began before the listeners, or an ``after_begin``
listener that runs before sharpit's, the event says that its statements are incomplete and gives no number that rests on
them. A statement the application executes itself on the connection of a session's open transaction counts as the
session's: SQLAlchemy does not tell the two apart. A session dropped without ``close()`` leaves its mark on a connection
that the application keeps: the mark is removed once the session is collected and the connection is used again.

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
from collections.abc import Iterable
from types import FrameType
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.capture.orm_journal import SOURCE, FlushKind, FlushWindow, SessionMeter
from sharpit.engine.sources import dispatch  # the module, not its names: dispatch imports this package

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import JournalSink
    from sharpit.engine.context import SharpitContext

OWNER = "_sharpit_orm"  # on a ``Connection``, the states whose transaction uses it: the statement listener reads it
MAX_SESSIONS = 100  # meters one request keeps: far more than a request opens, and at most a few hundred KB
MAX_FRAMES = 14
_SESSION_MODULE = "sqlalchemy.orm.session"
_KINDS = {"_autoflush": FlushKind.AUTO, "_prepare_impl": FlushKind.COMMIT}
_BEGIN_NESTED = "_take_snapshot"  # it flushes for ``begin_nested()``, which the application calls
_gaps = 0  # how often the listeners were removed: a meter that spans a gap missed events
_attached_ns = 0  # when the listeners were last attached: a request that began before may have done work unseen


class SessionState:
    """What sharpit keeps of one session. It holds neither the session nor its connections."""

    __slots__ = ("connections", "flush", "gaps", "left_out_of", "meter", "missed", "session")

    def __init__(self, session: Any) -> None:
        self.session = weakref.ref(session)
        self.missed = False  # the open transaction took a connection before the listeners saw it
        self.left_out_of: str | None = None  # the last request that had no room for it
        self.connections: list[weakref.ref[Any]] = []  # those marked with ``OWNER``, until the transaction ends
        self.flush: tuple[FlushWindow, weakref.ref[Any]] | None = None  # the open one, and its flush context
        self.meter: SessionMeter | None = None  # of the work outside a request
        self.gaps = _gaps


_states: weakref.WeakKeyDictionary[Any, SessionState] = weakref.WeakKeyDictionary()


def _state(session: Any, begun: Any = None) -> SessionState:
    """The session's state. ``begun`` is the connection its transaction takes at this moment."""
    state = _states.get(session)
    if state is None or state.gaps != _gaps:
        state = _states[session] = SessionState(session)
        state.missed = True  # also when the lines below raise
        root = session.get_transaction()
        taken: Any = {} if root is None else getattr(root, "_connections", None)  # no public name says it
        state.missed = taken is None or any(entry[0] is not begun for entry in taken.values())
    return state


def _outside_meter(state: SessionState, info: RequestInfo | None) -> SessionMeter:
    request_id = None if info is None else info.id
    if state.meter is None or state.meter.request_id != request_id:
        if state.meter is not None:
            _publish_outside(state)
        state.meter = SessionMeter(request_id)
    return state.meter


def _meter(state: SessionState) -> SessionMeter | None:
    """The meter of the session's work now; ``None`` for a request that is not sampled. The caller has left out
    sharpit's own work (``INTERNAL``)."""
    info = REQUEST.get()
    if info is not None and not info.call_returned:
        if not info.sampled:
            return None
        meter = info.orm_sessions.get(state) or _open(info, state)
    else:
        meter = _outside_meter(state, info)
    if meter is not None and state.missed:
        meter.incomplete = True
    return meter


def _open(info: RequestInfo, state: SessionState) -> SessionMeter | None:
    """A meter for a session new to the request, after the sessions that are gone are published: an event stream may
    open one per poll for as long as it lives. ``None`` for a session over the limit, which is counted once and stays
    out: an event of its later work would read as all of it."""
    if state.left_out_of == info.id:
        return None
    sessions = info.orm_sessions
    gone = [
        known
        for known in list(sessions)  # NOSONAR - snapshot: removing list() races with concurrent dict writes
        if known.session() is None
    ]
    journals = _request_journals() if gone else []
    for known in gone:
        if (ended := sessions.pop(known, None)) is not None:
            _publish(known, ended, journals)
    if len(sessions) < MAX_SESSIONS:
        meter = sessions[state] = SessionMeter(info.id)
        meter.incomplete = info.started_ns < _attached_ns
        return meter
    state.left_out_of = info.id
    for journal in journals or _request_journals():
        if journal is not None:
            journal.count_dropped(SOURCE)
    return None


def _request_journals() -> list[JournalSink | None]:
    """The journals of the request that runs now: its own context only."""
    return [ctx.capture.journal for ctx in dispatch.connection_targets(None, SOURCE)]


def _flush_kind(frame: FrameType | None) -> FlushKind:  # NOSONAR - per-flush frame walk; splitting adds calls
    """Who called ``Session.flush``: SQLAlchemy before a query, a commit, or anybody else.

    With another function in between, a wrapper of ``Session.flush`` and a hook that flushes look the same: unknown."""
    kind = FlushKind.UNKNOWN  # until the caller of ``flush`` is found
    flushing = False
    for _ in range(MAX_FRAMES):
        if frame is None:  # an async session's flush runs in a greenlet: its stack ends here
            return FlushKind.EXPLICIT if flushing else kind
        name = frame.f_code.co_name
        # read only where it decides something
        sqlalchemys = (flushing or name in _KINDS) and frame.f_globals.get("__name__") == _SESSION_MODULE
        if sqlalchemys and name in _KINDS:
            return _KINDS[name] if kind is FlushKind.UNKNOWN else FlushKind.UNKNOWN
        if name == "flush":  # ``Session.flush``, and a subclass's or a ``scoped_session``'s around it
            flushing = True
        elif flushing:
            if sqlalchemys and kind is FlushKind.UNKNOWN and name != _BEGIN_NESTED:
                return kind  # SQLAlchemy calls ``flush`` from a function that is not known here
            kind = FlushKind.EXPLICIT  # unless SQLAlchemy's own call is behind it
        frame = frame.f_back
    return kind


def before_flush(session: Any, flush_context: Any, instances: Any) -> None:
    del instances
    try:
        state = _state(session)
        meter = None if INTERNAL.get() else _meter(state)
        if meter is None:
            return
        meter.dirty += len(session.dirty)
        state.flush = FlushWindow(meter, _flush_kind(sys._getframe(1))), weakref.ref(flush_context)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's flush
        dispatch.routing_failed(exc)


def after_begin(session: Any, transaction: Any, connection: Any) -> None:
    """The session's transaction got ``connection``: its statements are the session's until the transaction ends."""
    try:
        state = _state(session, None if transaction.nested else connection)
        if not transaction.nested and next(iter(session.dispatch.after_begin), None) is not after_begin:
            state.missed = True  # a listener before this one may have sent statements
        owners = _live_owners(connection)
        if state not in owners:
            setattr(connection, OWNER, (*owners, state))
            state.connections.append(weakref.ref(connection))
        meter = None if INTERNAL.get() else _meter(state)
        # a savepoint uses the connection its parent has, and a session bound to a ``Connection`` acquires none
        if meter is not None and not transaction.nested and _acquired(transaction, connection):
            meter.acquired(connection.engine.pool)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's transaction
        dispatch.routing_failed(exc)


def _acquired(transaction: Any, connection: Any) -> bool:
    entry = getattr(transaction, "_connections", {}).get(connection)
    return entry is None or bool(entry[-1])  # its last field: the session closes this connection itself


def before_commit(session: Any) -> None:
    try:
        state = _state(session)
        if not INTERNAL.get() and (meter := _meter(state)) is not None:
            meter.sample(len(session.identity_map))
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's commit
        dispatch.routing_failed(exc)


def after_transaction_end(session: Any, transaction: Any) -> None:
    ended_ns = time.perf_counter_ns()  # first, so a flush ends before the bookkeeping below
    try:
        state = _states.get(session)
        if state is None:
            return
        if state.flush is not None:
            window, context = state.flush
            if getattr(context(), "transaction", None) is transaction:
                state.flush = None
                window.meter.flush_ended(window, ended_ns, len(session.identity_map))
        if transaction.parent is None:
            if state.meter is not None:
                _publish_outside(state)
            for ref in state.connections:
                if (connection := ref()) is not None:
                    _mark(connection, [owner for owner in getattr(connection, OWNER, ()) if owner is not state])
            state.connections.clear()
            state.missed = False
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's transaction
        dispatch.routing_failed(exc)


def _mark(connection: Any, owners: list[SessionState]) -> None:
    if owners:
        setattr(connection, OWNER, tuple(owners))
    else:
        connection.__dict__.pop(OWNER, None)  # a connection without a session costs its statements one lookup


def _live_owners(connection: Any) -> list[SessionState]:
    """The sessions that use the connection. One that was dropped without ``close()`` is forgotten here: nothing else
    reports its end."""
    marked = getattr(connection, OWNER, ())
    live = [state for state in marked if state.session() is not None]
    if len(live) < len(marked):
        _mark(connection, live)
    return live


def used_by_session(connection: Any) -> bool:
    """Whether an ORM session uses the connection now; one that was dropped without ``close()`` does not."""
    return hasattr(connection, OWNER) and bool(_live_owners(connection))


def statement(connection: Any, nanos: int, context: Any) -> None:
    """A statement ran on a connection that sessions use (the statement listener calls this)."""
    try:  # its own guard: a failure here never loses the statement's own row
        owners = getattr(connection, OWNER, ())
        if len(owners) != 1 or owners[0].session() is None:
            owners = _live_owners(connection)  # several, or one that is gone
        for state in owners:
            if state.gaps != _gaps or (meter := _meter(state)) is None:
                continue  # the statement listener has left out sharpit's own work
            if len(owners) == 1:
                meter.statement(nanos, meter.wrote or _wrote(context))
            else:  # any of them may have sent it
                meter.incomplete = True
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
    if meter is None:
        return
    pools = [connection.engine.pool for ref in state.connections if (connection := ref()) is not None]
    contexts = {id(ctx): ctx for pool in pools for ctx in dispatch.connection_targets(pool, SOURCE)}
    _publish(state, meter, [ctx.capture.journal for ctx in contexts.values()])


def publish_request(ctx: SharpitContext, info: RequestInfo) -> None:
    """Offer one event for each session that worked for the request."""
    sessions, info.orm_sessions = info.orm_sessions, {}
    # another install keeps the shared listeners attached: a suspended or uninstalled capture still takes nothing
    journal = ctx.capture.journal
    if journal is None or not journal.accepts(SOURCE) or not dispatch.routes_context(ctx):
        return
    if "sqlalchemy" not in ctx.capture.suspended_sources:
        for state, meter in list(sessions.items()):  # NOSONAR - snapshot: removing list() races with other threads
            _publish(state, meter, [journal])


def _publish(state: SessionState, meter: SessionMeter, journals: Iterable[JournalSink | None]) -> None:
    event = meter.event() if state.gaps == _gaps else None  # across a gap, events were missed
    if event is not None:
        for journal in journals:
            if journal is not None:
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
    global _gaps, _attached_ns  # noqa: PLW0603  # written under the lock, read lock-free
    orm = sys.modules.get("sqlalchemy.orm")
    if orm is None:
        return
    for name, fn in _LISTENERS.items():
        present = sa.event.contains(orm.Session, name, fn)
        if wanted and not present:
            # before the application's own: a statement that one of them sends is the session's too
            sa.event.listen(orm.Session, name, fn, insert=fn is after_begin)
            _attached_ns = time.perf_counter_ns()
        elif present and not wanted:
            sa.event.remove(orm.Session, name, fn)
            _gaps += 1
