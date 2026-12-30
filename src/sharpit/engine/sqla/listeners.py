"""Class-level statement and discovery listeners on ``Engine``, and which contexts they route to."""

# pyright: reportPrivateUsage=false
# the package was one module until 0.5.0; its submodules share private state

from __future__ import annotations

import contextlib
import sys
import time
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sharpit.engine import sqla as _sqla
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, TEST
from sharpit.engine.sources import dispatch  # the module, not its names: dispatch imports this package
from sharpit.engine.sqla import _lock
from sharpit.engine.sqla import connections as _connections
from sharpit.engine.sqla import leases as _leases
from sharpit.engine.sqla import orm as _orm
from sharpit.engine.sqla import session_events as _session_events
from sharpit.engine.sqla.dialect_source import connection_dialect
from sharpit.engine.sqla.inspect import EngineRegistry
from sharpit.engine.sqla.orm import (
    _eager_relationship_batches,
    _lazy_seen,
    _mapper_load,
    _record_relationship,
    _relationship_groups,
    _relationship_sites,
    _statement_sites,
    _unbounded_read_facts,
    _unbounded_read_missing_capture,
)
from sharpit.engine.sqltext import Dialect

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

STATEMENT_EVENTS = ("before_cursor_execute", "after_cursor_execute", "handle_error")
# the connection journal event: follow a connection, offer it when released, drop it when detached
POOL_EVENTS = ("checkout", "checkin", "detach")
DISCOVERY_EVENT = "engine_connect"
DISCOVERY_PANELS = (
    "alembic",
    "database-connection-pools",
    "health",
    "postgresql",
    "mysql",
    "oracle",
    "database-advisor",
    "sqlalchemy-statistics",
)  # panels that read the registered engines
START_KEY = "sharpit_sql_start"
_ORM_MODULE = "sqlalchemy.orm"

_discovery_contexts: weakref.WeakValueDictionary[str, SharpitContext] = weakref.WeakValueDictionary()
# what the listener reads per event: a plain tuple, refreshed on every change (iterating the dict is slow)
_discovery_refs: tuple[weakref.ref[SharpitContext], ...] = ()
# contexts that asked for statements through ``add`` (``routed`` reads it); weak, so a collected one stops counting
_statement_contexts: weakref.WeakValueDictionary[str, SharpitContext] = weakref.WeakValueDictionary()
_attached_contexts: set[str] = set()
_session = False  # the test-session sink wants statements too (spec 0.3.0 §8.1)


def engine_connect(conn: Any) -> None:
    """Step 4a: record the engine in the registry of the context it belongs to."""
    try:
        if INTERNAL.get():
            return
        contexts = [c for r in _discovery_refs if (c := r()) is not None]
        info = REQUEST.get()
        if info is not None:
            contexts = [c for c in contexts if c.context_id == info.context_id]
        elif len(contexts) != 1:
            return
        for ctx in contexts:
            if ctx.capture.engine_registry is not None:
                ctx.capture.engine_registry.add(conn.engine)
    except Exception as exc:  # noqa: BLE001 - a listener never changes the host's query
        dispatch.routing_failed(exc)


def before_cursor_execute(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    del cursor, statement, parameters, executemany
    try:
        if INTERNAL.get():
            return
        if TEST.get() is not None:  # inline: outside a test session there is no relationship to record
            _record_relationship(context)
        targets = dispatch.recording(conn.engine)  # routed once here; the after hook delivers to the same targets
        if not targets and dispatch.session_sink() is None and getattr(conn, _session_events.OWNER, None) is None:
            return
        start = (time.perf_counter_ns(), targets)
        if context is not None:
            context._sharpit_start = start  # noqa: SLF001
        else:
            conn.info[START_KEY] = start
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


def _pop_start(conn: Any, context: Any) -> tuple[int, list[SharpitContext]] | None:
    if context is not None:
        start = context.__dict__.pop("_sharpit_start", None)
        if start is not None:
            return start
    return conn.info.pop(START_KEY, None)


def _named(parameters: Any, context: Any, executemany: bool) -> tuple[Any, int | None]:
    """The parameters keyed by bind name, so the masker sees ``password`` and not ``0``, and the row count.

    ``compiled_parameters`` holds one dict per row after IN-list expansion (``a_1``, ``a_2``), also for an
    insertmanyvalues batch the DBAPI gets as one flat tuple. Without a compiled statement the DBAPI parameters are
    kept and masked by value.
    """
    rows = getattr(context, "compiled_parameters", None) if getattr(context, "compiled", None) is not None else None
    if not rows or not parameters:
        return parameters, None
    # shortcut: an insertmanyvalues execute split into pages (over insertmanyvalues_page_size rows, 1000 by default)
    # records every page with the whole execute's rows and count, since SQLAlchemy does not show the listener which
    # page it is; still masked. Upgrade if per-page batch sizes matter: track the page offset on the context.
    return (rows, len(rows)) if executemany else (rows[0], None)


def _emit(
    state: tuple[int, list[SharpitContext]],
    conn: Any,
    statement: str,
    parameters: Any,
    executemany: bool,
    rowcount: int,
    error: BaseException | None,
    batch_size: int | None = None,
    context: Any = None,
) -> None:
    started, targets = state
    duration = time.perf_counter_ns() - started
    if getattr(conn, _session_events.OWNER, None) is not None:  # inline: Core pays one lookup
        _session_events.statement(conn, duration, context)
        if not targets and dispatch.session_sink() is None:
            return  # nobody else takes the statement
    try:
        connection_id: str | None = hex(id(conn.connection.dbapi_connection))
    except Exception:  # noqa: BLE001 - an invalidated connection has no DBAPI connection
        connection_id = None
    engine = conn.engine
    dialect = connection_dialect(conn, engine)
    dispatch.deliver(
        dispatch.SqlEvent(
            "sqlalchemy",
            statement,
            parameters,
            executemany,
            batch_size,
            started,
            duration,
            rowcount,
            error,
            connection_id,
            engine,
            Dialect.UNSUPPORTED if dialect is None else dialect,
        ),  # fmt: skip
        targets,
    )


def after_cursor_execute(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    try:
        start = None if context is None else context.__dict__.pop("_sharpit_start", None)  # inline: the usual case
        if start is None:
            start = _pop_start(conn, context)
        if start is not None:
            parameters, rows = _named(parameters, context, executemany)
            _emit(start, conn, statement, parameters, executemany, getattr(cursor, "rowcount", -1), None, rows, context)
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


def handle_error(exception_context: Any) -> None:
    try:
        context = exception_context.execution_context
        conn = exception_context.connection
        if conn is None:  # no connection: a connect failed, or a pre-ping
            _connections.failed(exception_context)
            return
        start = _pop_start(conn, context)
        if start is not None:
            error = exception_context.sqlalchemy_exception or exception_context.original_exception
            executemany = bool(getattr(context, "executemany", False))
            parameters, rows = _named(exception_context.parameters, context, executemany)
            _emit(start, conn, exception_context.statement or "", parameters, executemany, -1, error, rows, context)
    except Exception as exc:  # noqa: BLE001
        dispatch.routing_failed(exc)


_LISTENERS: dict[str, Callable[..., None]] = {
    DISCOVERY_EVENT: engine_connect,
    "before_cursor_execute": before_cursor_execute,
    "after_cursor_execute": after_cursor_execute,
    "handle_error": handle_error,
    "checkout": _connections.checkout,
    "checkin": _connections.checkin,
    "detach": _connections.detach,
}


def _journals(ctx: SharpitContext, source: str) -> bool:
    """Whether ``ctx``'s journal is configured for ``source`` (BootUI ``journal.records(CONNECTION)``)."""
    journal = ctx.capture.journal
    return journal is not None and (journal.sources is None or source in journal.sources)


def _target(sa: Any, name: str) -> Any:
    """The class a listener sits on: the pool events belong to ``Pool``, the rest to ``Engine``."""
    return sa.pool.Pool if name in POOL_EVENTS else sa.engine.Engine


def _sync_listeners() -> None:
    """Listen while a context needs the event, remove once none does (callers hold ``_lock``)."""
    # swapped whole under the lock, read lock-free
    global _discovery_refs  # noqa: PLW0603
    _discovery_refs = tuple(weakref.ref(c) for c in _discovery_contexts.values())
    sa = _sqla.sqlalchemy_module()
    if sa is None:
        return
    followed = any(_journals(c, _connections.SOURCE) for c in _statement_contexts.values())
    wanted = {
        DISCOVERY_EVENT: bool(_discovery_contexts),
        **dict.fromkeys(STATEMENT_EVENTS, bool(_statement_contexts) or _session),
        **dict.fromkeys(POOL_EVENTS, followed),
    }
    for name, fn in _LISTENERS.items():
        target = _target(sa, name)
        present = sa.event.contains(target, name, fn)
        if wanted[name] and not present:
            sa.event.listen(target, name, fn)
            if name == POOL_EVENTS[-1]:
                _leases.follow()
        elif present and not wanted[name]:
            sa.event.remove(target, name, fn)
    if not followed:
        _leases.forget()
    _session_events.sync(sa, any(_journals(c, _session_events.SOURCE) for c in _statement_contexts.values()))


def _rollback_add(
    ctx: SharpitContext,
    *,
    statements: bool,
    discovery: bool,
    had_statements: bool,
    had_discovery: bool,
    had_dispatch: bool,
) -> None:
    if statements and not had_statements:
        _statement_contexts.pop(ctx.context_id, None)
        if not had_dispatch:
            dispatch.remove_context(ctx)
    if discovery and not had_discovery:
        _discovery_contexts.pop(ctx.context_id, None)
    with contextlib.suppress(Exception):
        _sync_listeners()


def add(ctx: SharpitContext, *, statements: bool, discovery: bool) -> bool:
    """Route statements and/or engine discovery to ``ctx``; False while SQLAlchemy is not imported (retry later)."""
    # Safe to return False when neither is requested: nothing needs routing, and callers do not retry this path.
    if _sqla.sqlalchemy_module() is None or (not statements and not discovery):
        return False
    with _lock:
        had_statements = ctx.context_id in _statement_contexts
        had_discovery = ctx.context_id in _discovery_contexts
        had_dispatch = dispatch.routes_context(ctx)
        if statements:
            dispatch.add_context(ctx)
            _statement_contexts[ctx.context_id] = ctx
        if discovery:
            _discovery_contexts[ctx.context_id] = ctx
        try:
            _sync_listeners()
        except Exception:
            _rollback_add(
                ctx,
                statements=statements,
                discovery=discovery,
                had_statements=had_statements,
                had_discovery=had_discovery,
                had_dispatch=had_dispatch,
            )
            raise
        registry = ctx.capture.engine_registry
        if isinstance(registry, EngineRegistry):
            for engine in ctx.engines:
                registry.add(engine)
            for _, engine in registry.engines():
                _leases.observe(engine.pool)
        if statements:
            _attached_contexts.add(ctx.context_id)
    return True


def remove(ctx: SharpitContext) -> None:
    with _lock:
        dispatch.remove_context(ctx)
        if _statement_contexts.pop(ctx.context_id, None) is not None:
            ctx.capture.connections_interrupted = True
        _discovery_contexts.pop(ctx.context_id, None)
        _sync_listeners()


def routes_statements(ctx: SharpitContext) -> bool:
    """``ctx`` still takes SQLAlchemy events: ``add`` routed it, and no suspend or uninstall (``remove``) has since."""
    return _statement_contexts.get(ctx.context_id) is ctx


def detach_all() -> None:
    """Forget every context and remove every listener (tests start from a clean slate with it)."""
    global _session  # noqa: PLW0603
    with _lock:
        dispatch.clear_contexts()
        _statement_contexts.clear()
        _discovery_contexts.clear()
        _attached_contexts.clear()
        _session = False
        _relationship_groups.clear()
        _relationship_sites.clear()
        _statement_sites.clear()
        _eager_relationship_batches.clear()
        _lazy_seen.clear()
        _sync_listeners()


def attach_session() -> bool:
    """Keep the statement listeners on for the test-session sink; False while SQLAlchemy is not imported (retry)."""
    global _session  # noqa: PLW0603 - read by _sync_listeners under the lock
    if _sqla.sqlalchemy_module() is None:
        return False
    with _lock:
        if not _session:
            _unbounded_read_facts.clear()
        _session = True
        _sync_listeners()
        sa = _sqla.sqlalchemy_module()
        orm = sys.modules.get(_ORM_MODULE)
        if sa is not None and orm is not None and not sa.event.contains(orm.Mapper, "load", _mapper_load):
            sa.event.listen(orm.Mapper, "load", _mapper_load)
    return True


def detach_session() -> None:
    global _session  # noqa: PLW0603
    with _lock:
        _session = False
        sa = _sqla.sqlalchemy_module()
        orm = sys.modules.get(_ORM_MODULE)
        if sa is not None and orm is not None and sa.event.contains(orm.Mapper, "load", _mapper_load):
            sa.event.remove(orm.Mapper, "load", _mapper_load)
        _unbounded_read_missing_capture.clear()
        _orm._unbounded_read_capture_missing = False
        _orm._unbounded_read_request_seen = False
        _orm._unbounded_read_factor = 2
        _relationship_groups.clear()
        _relationship_sites.clear()
        _statement_sites.clear()
        _eager_relationship_batches.clear()
        _lazy_seen.clear()
        _sync_listeners()


def routed(ctx: SharpitContext) -> tuple[bool, bool]:
    """``(statements, discovery)``: whether ``ctx`` receives traced statements and discovered engines."""
    with _lock:
        return ctx.context_id in _statement_contexts, ctx.context_id in _discovery_contexts


def following_connections(ctx: SharpitContext) -> bool:
    """Whether the pool listener runs for ``ctx``: the ``connection`` journal event can be produced."""
    with _lock:
        armed = attached()
        return ctx.context_id in _statement_contexts and all(armed[name] for name in POOL_EVENTS)


def following_sessions(ctx: SharpitContext) -> bool:
    """Whether the ORM session listeners run for ``ctx``: the ``orm`` journal event can be produced."""
    with _lock:
        sa = _sqla.sqlalchemy_module()
        return sa is not None and ctx.context_id in _statement_contexts and _session_events.attached(sa)


def sessions_unavailable_reason(ctx: SharpitContext) -> str | None:
    """Why no ORM session is recorded though SQLAlchemy is there and not suspended, else ``None``."""
    if ctx.capture.sql_trace is None:  # the session listeners come with the statement listeners
        return f"{_sqla.tracing_unavailable_reason(ctx) or 'The SQL Trace panel is disabled'}."
    if _sqla.sqlalchemy_module() is None or _sqla.SQLALCHEMY in ctx.capture.suspended_sources:
        return None
    if _ORM_MODULE not in sys.modules:
        return "sqlalchemy.orm is not imported by this application."
    return None if following_sessions(ctx) else "sqlalchemy.orm was imported after the listeners were attached."


def following_statements(ctx: SharpitContext) -> bool:
    """Whether the statement listeners run for ``ctx``: SQLAlchemy statements can be recorded."""
    with _lock:
        armed = attached()
        return ctx.context_id in _statement_contexts and all(armed[name] for name in STATEMENT_EVENTS)


def listeners_were_attached(ctx: SharpitContext) -> bool:
    """Whether statement listeners were successfully attached at least once for ``ctx``."""
    with _lock:
        return ctx.context_id in _attached_contexts


def note_request_captured() -> None:
    if not _session:
        return
    with _lock:
        _orm._unbounded_read_request_seen = True


def attached() -> dict[str, bool]:
    """Event name -> whether sharpit's class-level listener is on ``Engine`` (``Pool`` for the pool events)."""
    sa = _sqla.sqlalchemy_module()
    if sa is None:
        return dict.fromkeys(_LISTENERS, False)
    return {name: bool(sa.event.contains(_target(sa, name), name, fn)) for name, fn in _LISTENERS.items()}
