"""The SQLAlchemy bridge (spec §6.1 steps 4a/4b, §6.2): engine registry, class-level listeners, statement routing.

sharpit never imports SQLAlchemy: it reads ``sys.modules``, so an app that does not use it pays nothing, and the
listeners attach at install, at startup or on the first request, whichever first finds it imported. Listeners are
class-level on ``Engine`` (they see engines created before and after install) and shared by every installed
context and the test session; ``sources.dispatch`` sends each statement to the contexts it belongs to.
"""

from __future__ import annotations

import logging
import sys
import threading
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.correlation import TEST  # sqla.TEST, as the single module exposed it
from sharpit.engine.sources import sqlite

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

logger = logging.getLogger("sharpit")
SQLA_LISTENERS = "sqla-listeners"  # the capture hook of these listeners, as low-footprint mode lists it
UNAVAILABLE = "SQLAlchemy is not imported by this application"
TRACING_DISABLED = "SQL tracing is disabled via SHARPIT_SQL_TRACE_ENABLED=false"
_lock = threading.Lock()  # one lock for the whole package (listeners, ORM facts, connection events)


def sqlalchemy_module() -> Any | None:
    """The imported ``sqlalchemy`` module when it is 2.0 or later, else ``None``; never imports it."""
    module = sys.modules.get("sqlalchemy")
    version = str(getattr(module, "__version__", "0"))
    try:
        major = int(version.split(".", 1)[0])
    except ValueError:
        return None
    return module if module is not None and major >= 2 else None


def unavailable_reason() -> str | None:
    """Why the SQLAlchemy-backed panels are empty: not imported, or imported but older than 2.0."""
    module = sys.modules.get("sqlalchemy")
    if module is None:
        return UNAVAILABLE
    if sqlalchemy_module() is None:
        return f"SQLAlchemy {getattr(module, '__version__', '?')} is imported, but sharpit needs 2.0 or later"
    return None


def sqlite3_traced(ctx: SharpitContext) -> bool:
    """The raw sqlite3 source feeds this context: its own switch is on and the patch is in (any holder's)."""
    return ctx.settings.sql_trace_sqlite3_enabled and sqlite.is_attached()


SQLALCHEMY, SQLITE3 = "sqlalchemy", "sqlite3"  # the two SQL sources, as ``dispatch`` names them
WATCHED = ("SQL through SQLAlchemy", "SQL through sqlite3.connect")  # as a pass of the runtime gate names the two
NOT_WRAPPED = "No SQLAlchemy engine is traced yet."
# SqlCapture.NOT_RECORDED with sharpit's recorders
NOT_RECORDED = (
    "This application's database access is not recorded: sharpit records statements through SQLAlchemy (2.0+) and"
    " the sqlite3 module, and no SQLAlchemy engine is attached to it and no sqlite3 statement has reached it."
)
SUSPENDED_ALL = (
    "SQL capture is suspended (the SQL hook of every database in use here is detached), so no statement is recorded."
)
_SUSPENDED = {
    SQLALCHEMY: "SQL capture is suspended for SQLAlchemy (its hook is detached), so its statements are not counted.",
    SQLITE3: "SQL capture is suspended for sqlite3 (its hook is detached), so its statements are not counted.",
}


def _in_use(ctx: SharpitContext) -> dict[str, bool]:
    """Which SQL sources have a database in use here: a statement routed here, or (SQLAlchemy) an engine registered."""
    capture = ctx.capture
    registry = capture.engine_registry
    sqla_in_use = SQLALCHEMY in capture.sql_delivered or (
        registry is not None
        and registry.seen_any
        and (following_statements(ctx) or SQLALCHEMY in capture.suspended_sources)
    )
    return {
        # seen_any is write-once: the registry holds engines weakly, so a collected engine stays a database used here
        SQLALCHEMY: sqla_in_use,
        SQLITE3: SQLITE3 in capture.sql_delivered,
    }


def sources_recorded(ctx: SharpitContext) -> tuple[bool, str | None]:
    """``SqlCapture.of``'s second branch for ``ctx``: is a database in use here, and is its hook attached.

    BootUI's fact is known at wrap time (``SqlTraceRecorder.hasWrappedDataSource``): a SQLAlchemy engine registered
    with this context is the analogue, and any source counts once one of its statements was routed here
    (``dispatch.recording``, write-once, so a paused or suspended capture keeps its database). A hook detached from a
    source in use is named (``recordedExcept``); every one detached: not recorded.
    """
    used = _in_use(ctx)
    suspended = ctx.capture.suspended_sources
    live = [s for s, in_use in used.items() if in_use and s not in suspended]
    missed = [s for s, in_use in used.items() if in_use and s in suspended]
    unsupported = unavailable_reason()
    extra = [] if unsupported in {None, UNAVAILABLE} else [f"{unsupported}, so its statements are not counted."]
    if live:
        return True, " ".join([*(_SUSPENDED[s] for s in missed), *extra]) or None
    return False, " ".join([SUSPENDED_ALL if missed else NOT_RECORDED, *extra])


def sql_trace_wrapped(ctx: SharpitContext) -> bool:
    """Whether ``ctx`` has wrapped a SQL source: listeners are attached, an engine is registered, or SQL ran."""
    recorder = ctx.capture.sql_trace
    if (
        sqlite3_traced(ctx)
        or following_statements(ctx)
        or bool(ctx.capture.sql_delivered)
        or (recorder is not None and recorder.totals().statements > 0)
    ):
        return True
    return SQLALCHEMY in ctx.capture.suspended_sources and listeners_were_attached(ctx)


def tracing_unavailable_reason(ctx: SharpitContext) -> str | None:
    """Unavailable reason when SQL tracing is disabled or SQLAlchemy 2.0+ is absent."""
    if not ctx.settings.sql_trace_enabled:
        return TRACING_DISABLED
    return None if sqlite3_traced(ctx) else unavailable_reason()


def sql_trace_unavailable_reason(ctx: SharpitContext) -> str | None:
    """Unavailable reason for the SQL Trace panel, report, and insights."""
    reason = tracing_unavailable_reason(ctx)
    if reason is not None:
        return reason
    return None if sql_trace_wrapped(ctx) else NOT_WRAPPED


# the submodules import the names above, so they load after them
from sharpit.engine.sqla.events import (  # noqa: E402
    CONNECTION_EVENTS,
    ConnectionEvent,
    add_connection_listener,
)
from sharpit.engine.sqla.inspect import (  # noqa: E402
    EngineRegistry,
    live_engine_drivers,
    maximum_pool_size,
)
from sharpit.engine.sqla.listeners import (  # noqa: E402
    DISCOVERY_EVENT,
    DISCOVERY_PANELS,
    START_KEY,
    STATEMENT_EVENTS,
    add,
    after_cursor_execute,
    attach_session,
    attached,
    before_cursor_execute,
    detach_all,
    detach_session,
    engine_connect,
    following_connections,
    following_sessions,
    following_statements,
    handle_error,
    listeners_were_attached,
    note_request_captured,
    remove,
    routed,
    sessions_unavailable_reason,
)
from sharpit.engine.sqla.orm import (  # noqa: E402
    GENERIC_BATCH,
    MAX_STATEMENT_SITES,
    RELATIONSHIP_KEY,
    apply_relationship_facts,
    apply_unbounded_read_facts,
    set_identity_key,
    set_unbounded_read_factor,
    unbounded_read_capture_limitation_needed,
)
from sharpit.engine.sqla.readonly import (  # noqa: E402
    READ_ONLY_REFUSED,
    SHARED_CONNECTION_REFUSED,
    ReadOnlyUnavailable,
    bounded,
    bounded_read_only,
    is_internal,
    run_db_read,
)
from sharpit.engine.sqla.session_events import publish_request  # noqa: E402

__all__ = [
    "TEST",
    "CONNECTION_EVENTS",
    "ConnectionEvent",
    "DISCOVERY_EVENT",
    "DISCOVERY_PANELS",
    "EngineRegistry",
    "GENERIC_BATCH",
    "MAX_STATEMENT_SITES",
    "NOT_RECORDED",
    "NOT_WRAPPED",
    "READ_ONLY_REFUSED",
    "SHARED_CONNECTION_REFUSED",
    "RELATIONSHIP_KEY",
    "ReadOnlyUnavailable",
    "START_KEY",
    "STATEMENT_EVENTS",
    "TRACING_DISABLED",
    "UNAVAILABLE",
    "WATCHED",
    "add",
    "add_connection_listener",
    "after_cursor_execute",
    "apply_relationship_facts",
    "apply_unbounded_read_facts",
    "attach_session",
    "attached",
    "before_cursor_execute",
    "bounded",
    "bounded_read_only",
    "detach_all",
    "detach_session",
    "engine_connect",
    "following_connections",
    "following_sessions",
    "following_statements",
    "handle_error",
    "is_internal",
    "listeners_were_attached",
    "live_engine_drivers",
    "maximum_pool_size",
    "logger",
    "note_request_captured",
    "remove",
    "publish_request",
    "routed",
    "run_db_read",
    "sessions_unavailable_reason",
    "set_identity_key",
    "set_unbounded_read_factor",
    "SQLALCHEMY",
    "SQLITE3",
    "NOT_RECORDED",
    "SUSPENDED_ALL",
    "sources_recorded",
    "sql_trace_unavailable_reason",
    "sql_trace_wrapped",
    "sqlalchemy_module",
    "sqlite3_traced",
    "tracing_unavailable_reason",
    "unavailable_reason",
    "unbounded_read_capture_limitation_needed",
]
