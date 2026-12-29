"""Request capture on the host app (spec §6.1, §7.1, §9): a pure ASGI middleware and the wiring that owns the hooks.

Pure ASGI, never ``BaseHTTPMiddleware``: that runs the endpoint in another task (contextvars set downstream are
invisible here) and buffers streaming bodies. Only ``receive`` and ``send`` are wrapped.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from starlette.middleware.errors import ServerErrorMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import sharpit.fastapi.capture_exceptions as capture_exceptions
import sharpit.fastapi.sink_ownership as sink_ownership
from sharpit.engine import sqla
from sharpit.engine.capture import route_path, under
from sharpit.engine.capture.correlation import REQUEST, RequestInfo, decide_failed, new_request_id
from sharpit.engine.capture.exchanges import exchange_row, failed_or_slow, http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.journal_events import ORIGIN_BACKGROUND_TASK, ORIGIN_YIELD_DEPENDENCY
from sharpit.engine.capture.logtail import SharpitLogHandler
from sharpit.engine.capture.mail import HOOK as MAIL_HOOK
from sharpit.engine.capture.mail import ensure_wrapped as ensure_mail_wrapped
from sharpit.engine.capture.outbound import HOOK as OUTBOUND_HOOK
from sharpit.engine.capture.outbound import SOURCE as OUTBOUND_SOURCE
from sharpit.engine.capture.outbound import OutboundRecorder
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.securitylogs import attach as attach_security_logs
from sharpit.engine.capture.transaction_journal import failure_class
from sharpit.engine.capture.transactions import SOURCE as TRANSACTIONS_SOURCE
from sharpit.engine.capture.transactions import TransactionRecorder
from sharpit.engine.collectors.sideeffects.arming import arm_sensors
from sharpit.engine.context import application_family
from sharpit.engine.panels import panel_is_implemented
from sharpit.engine.sensors import gc_pauses
from sharpit.engine.sources import dispatch, sqlite
from sharpit.engine.sqla import SQLA_LISTENERS
from sharpit.fastapi.request_id_header import with_request_id_header

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext
    from sharpit.settings import SharpitSettings

logger = logging.getLogger("sharpit")


def _request_sampler(settings: SharpitSettings) -> RequestSampler | None:
    """``None`` while sampling is off, so that a request then costs no decision; always so in a test session."""
    if not settings.runtime_journal_sampling_enabled or dispatch.session_sink() is not None:
        return None
    return RequestSampler(
        SamplingSettings(
            threshold_per_second=settings.runtime_journal_sampling_threshold_per_second,
            target_per_second=settings.runtime_journal_sampling_target_per_second,
            per_route_floor_per_second=settings.runtime_journal_sampling_per_route_floor_per_second,
        )
    )


def _panel_enabled(ctx: SharpitContext, panel_id: str) -> bool:
    return panel_is_implemented(panel_id) and ctx.settings.panels[panel_id].enabled


CAPTURE_TOO_LATE = "request capture unavailable: install() ran after the app started"
CAPTURE_TOO_LATE_REASON = "Request capture is unavailable: install() ran after the app started"
CAPTURE_PANELS = (
    "http-exchanges",
    "exceptions",
    "sql-trace",
    "activity",
    "security-logs",
)  # any implemented, enabled request-capture panel needs the middleware
LOG_PANELS = (
    "log-tail",
    "exceptions",
)  # either enabled needs the log handler (spec §6.1 step 3), as does a journal listing `log`
LOG_TAIL_DETACHED_REASON = (
    "The sharpit log handler is not on the root logger: the app reconfigured logging (dictConfig or "
    "basicConfig(force=True)) after startup, or the app has not started"
)
SEVERAL_WORKERS = (
    "sharpit sees several worker processes: each worker has its own capture buffers and streams, and a generated "
    "authentication token works only in the worker that printed it. Set SHARPIT_AUTHENTICATION_TOKEN for remote access."
)
PROBE_HEADER = b"x-sharpit-probe"
PROBE_EXTENSION = "sharpit.probe"


def _is_probe_header_entry(h: object) -> bool:
    if isinstance(h, (tuple, list)):
        seq = cast("Sequence[object]", h)
        return len(seq) >= 1 and seq[0] == PROBE_HEADER
    return False


# low-footprint registry entries: each name is spelled only here
HOOK_CAPTURE_MIDDLEWARE = "capture-middleware"
HOOK_SECURITY_LOG = "security-log"
REQUEST_START = "request start"  # hook name in the one-time capture warning
HOOK_LOG_HANDLER = "log-handler"
HOOK_SQLA_LISTENERS = SQLA_LISTENERS
HOOK_SQLITE_LISTENERS = "sqlite-listeners"
HOOK_TRACES = "traces"
HOOK_TRANSACTIONS = TRANSACTIONS_SOURCE
HOOK_RUNTIME_JOURNAL = RuntimeJournal.name
HOOK_MAIL = MAIL_HOOK
HOOK_OUTBOUND_HTTP = OUTBOUND_HOOK
HOOK_GC_PAUSES = "gc-pauses"
HOOK_NAMES = frozenset(
    {
        HOOK_CAPTURE_MIDDLEWARE,
        HOOK_SECURITY_LOG,
        capture_exceptions.HOOK_EXCEPTION_HANDLERS,
        HOOK_LOG_HANDLER,
        HOOK_SQLA_LISTENERS,
        HOOK_SQLITE_LISTENERS,
        HOOK_TRACES,
        HOOK_TRANSACTIONS,
        HOOK_RUNTIME_JOURNAL,
        HOOK_MAIL,
        HOOK_OUTBOUND_HTTP,
        HOOK_GC_PAUSES,
    }
)


def several_workers(environ: Mapping[str, str], argv: Sequence[str]) -> bool:
    """What the process can tell (spec §10): ``WEB_CONCURRENCY`` > 1, or ``--workers N`` / ``-w N`` > 1 in argv
    (uvicorn's spawned workers and gunicorn's forked ones keep the parent's argv)."""
    counts = [environ.get("WEB_CONCURRENCY", "")]
    for i, arg in enumerate(argv):
        if arg in ("--workers", "-w") and i + 1 < len(argv):
            counts.append(argv[i + 1])
        elif arg.startswith("--workers="):
            counts.append(arg.partition("=")[2])
    return any(c.strip().isascii() and c.strip().isdecimal() and int(c) > 1 for c in counts)


def _outcome(status: int | None, failed: bool, cancelled: bool, disconnected: bool) -> tuple[int, bool]:
    """The recorded status and error flag of a finished request."""
    if status is not None:  # the status that went out is the status; anything after is an error
        return status, failed or cancelled or disconnected
    if failed:  # ServerErrorMiddleware sends the 500 after us
        return 500, True
    if disconnected or cancelled:  # nginx's "client closed request"
        return 499, False
    return 500, True  # returned without a response: the server answers 500


class _request_end_guard:  # noqa: N801 - entered several times a request; cheaper than a generator's context manager
    """``lost``: the context whose http completion a failure here loses (counted as an http drop)."""

    __slots__ = ("_lost", "_wiring")

    def __init__(self, wiring: CaptureWiring, lost: SharpitContext | None = None) -> None:
        self._wiring, self._lost = wiring, lost

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, _traceback: object) -> bool:
        if (
            exc is None or kind is None or not issubclass(kind, Exception)
        ):  # nothing raised, or a cancellation, which goes on
            return False
        self._wiring.hook_failed("request end", exc)
        if self._lost is not None:
            _lose_http(self._lost)
        return True


def _lose_http(ctx: SharpitContext) -> None:
    """A request the capture could not journal is an http drop, so a route is never reported absent because of it."""
    if (journal := ctx.capture.journal) is not None:
        journal.count_dropped("http")


def _header(headers: Iterable[tuple[bytes, bytes]], name: bytes) -> bytes:
    return b",".join([value for key, value in headers if key == name]).strip().lower()


def _sampled(journal: RuntimeJournal, scope: Scope, path: str) -> bool:
    """Whether a request is recorded in full, with a sampler installed. A test session reads every request, so none is
    left out of it; the probe answers with the id of its request; an event stream is one long answer, not one of many.
    Only the ``Accept`` a browser's ``EventSource`` sends asks for one: other clients list the type beside others."""
    extensions: dict[str, Any] = scope.get("extensions") or {}
    return (
        dispatch.session_sink() is not None
        or bool(extensions.get(PROBE_EXTENSION))
        or _header(scope["headers"], b"accept") == b"text/event-stream"
        or journal.sample_request(scope["method"], path)
    )


def _start_request_sensors(ctx: SharpitContext) -> None:
    if ctx.capture.sensors is not None:
        ctx.capture.sensors.request_started()


def _miss_request_sensors(ctx: SharpitContext, scope: Scope) -> None:
    """A host request passes the capture by: what it does is compared with nothing."""
    with contextlib.suppress(Exception):
        if ctx.capture.sensors is not None and not under(route_path(scope), ctx.settings.path):
            ctx.capture.sensors.request_missed()


def _keep_sql_sources(ctx: SharpitContext) -> None:
    """The state of a SQL source is lost when it is detached; what it did not record is not."""
    if ctx.capture.sensors is not None:
        ctx.capture.sensors.keep_sources()


def _end_request_sensors(ctx: SharpitContext, request_id: str) -> None:
    if ctx.capture.sensors is not None:
        ctx.capture.sensors.request_ended(request_id)


def _note_gc_pauses(ctx: SharpitContext, journal: RuntimeJournal, event: dict[str, str | int | bool | None]) -> None:
    if ctx.capture.gc_pauses is not None:
        ctx.capture.gc_pauses.charge(event)
        ctx.capture.gc_pauses.publish(journal)


def _needs_log_handler(ctx: SharpitContext, journal: RuntimeJournal | None) -> bool:
    """A log panel enabled, or a journal that lists ``log``: BootUI installs its journal appender whenever the journal
    records it (BootUiEngineConfiguration), though no log panel is enabled."""
    return any(_panel_enabled(ctx, p) for p in LOG_PANELS) or (journal is not None and journal.accepts("log"))


def sqlite_holder(ctx: SharpitContext) -> str:
    return f"console:{ctx.context_id}"


def _sqlite_traced(ctx: SharpitContext) -> bool:
    return ctx.capture.sql_trace is not None and ctx.settings.sql_trace_sqlite3_enabled


def _nothing() -> None:
    return None


def _watch_dependency_exit(scope: Scope, on_exit: Callable[[object, object, object], None]) -> object:
    """Call ``on_exit`` before the first ``yield`` dependency of the request exits. FastAPI keeps their exits on the
    stack returned; without one (or without the stack's own list, a detail of ``contextlib``) nothing is marked."""
    stack = scope.get("fastapi_inner_astack")
    if getattr(stack, "_exit_callbacks", None) and isinstance(stack, contextlib.AsyncExitStack):
        stack.push(on_exit)
        return cast("object", stack)
    return None


# None when another library has replaced the method: no frame has that code, so nothing is recognised
_RUN_EXITS = getattr(contextlib.AsyncExitStack.__aexit__, "__code__", None)
_ANSWER_ERROR = getattr(ServerErrorMiddleware.__call__, "__code__", None)


def _passed(raised: Exception, code: object, local: str, value: object) -> bool:
    """Whether ``raised`` left a call of ``code`` whose ``local`` is ``value``, read from its traceback."""
    trace = raised.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code is code and trace.tb_frame.f_locals.get(local, _nothing) is value:
            return True
        trace = trace.tb_next
    return False


def wiring_of(ctx: SharpitContext) -> CaptureWiring | None:
    """The context's wiring as this adapter's own type (the engine only knows the ``CaptureHooks`` port)."""
    return cast("CaptureWiring | None", ctx.capture.wiring)


class _WiringHook:
    """One installed capture hook as a ``HookRegistry`` entry: suspends and resumes only itself."""

    def __init__(self, name: str, wiring: CaptureWiring, discard: Callable[[], None] = _nothing) -> None:
        self.name = name
        self.wiring = wiring
        self._discard = discard

    def suspend(self) -> None:
        self.wiring.suspend_hook(self.name)

    def resume(self) -> None:
        self.wiring.resume_hook(self.name)

    def discard(self) -> None:
        self._discard()


class CaptureWiring:
    """Owns which capture hooks are attached for one context; every method is idempotent.

    ``detach`` (lifespan shutdown, ``SharpitHandle.uninstall_capture()``) turns the middleware into a pass-through,
    since a built middleware stack cannot shrink; the next lifespan startup attaches again.
    """

    def __init__(self) -> None:
        self.app: Any = None
        self.middleware_added = False
        self.capture_too_late = False  # Starlette refused the middleware: the http source records nothing
        self.detached = False
        self.started = False  # startup or first request has run its checks
        self.log_handler: SharpitLogHandler | None = None
        self.log_attached: list[logging.Logger] = []  # every logger the handler was added to, removed on detach
        self._warned: set[str] = set()
        # 0.4.0 slots (lane F), inert until their lanes fill them
        self.on_security_event: Callable[[Scope, int], None] | None = None  # B-security-logs: 401/403 exchanges
        self.span_processor: object | None = None  # A-traces: one lazily re-armed SDK span processor
        self._armed: set[int] = set()  # id() of each CaptureState.attachers entry whose remover is in teardowns
        self.suspended_hooks: set[str] = set()  # registry entries suspended by name (low-footprint)
        self._context: SharpitContext | None = None
        self._lane_of: dict[int, str] = {}  # id() of a lane attacher -> its registry name
        self._removers: dict[int, Callable[[], None]] = {}  # id() of an armed lane attacher -> its remover
        self._actions: dict[str, tuple[Callable[[], None], Callable[[], None]]] = {}  # name -> (suspend, resume)

    def _register(self, ctx: SharpitContext, name: str, discard: Callable[[], None] = _nothing) -> None:
        ctx.capture.hooks.register(_WiringHook(name, self, discard))

    def add_lane(
        self,
        ctx: SharpitContext,
        name: str,
        attacher: Callable[[], Callable[[], None] | None],
        discard: Callable[[], None] = _nothing,
    ) -> None:
        """A lane's attacher (``CaptureState.attachers``) that is its own registry entry ``name``."""
        ctx.capture.attachers.append(attacher)
        self._lane_of[id(attacher)] = name
        self._actions[name] = (lambda: self._suspend_lane(ctx, name), lambda: self._run_attachers(ctx, name))
        self._register(ctx, name, discard)

    def _register_installed(self, ctx: SharpitContext) -> None:
        """One registry entry per hook installed at install time (the middleware and lanes register themselves)."""
        installed = {
            HOOK_SECURITY_LOG: (self.on_security_event is not None, ctx.capture.security_logs),
            HOOK_LOG_HANDLER: (self.log_handler is not None, ctx.capture.log_tail),
            capture_exceptions.HOOK_EXCEPTION_HANDLERS: (ctx.capture.exceptions is not None, ctx.capture.exceptions),
            HOOK_SQLA_LISTENERS: (True, ctx.capture.sql_trace),
            HOOK_SQLITE_LISTENERS: (_sqlite_traced(ctx), None),
        }
        for name, (present, buffer) in installed.items():
            if present:
                self._register(ctx, name, buffer.clear if buffer is not None else _nothing)

    def _attach_journal(self, ctx: SharpitContext) -> RuntimeJournal | None:
        if not ctx.settings.runtime_journal_enabled:
            return None
        journal = ctx.capture.journal = RuntimeJournal(
            max_events=ctx.settings.runtime_journal_max_events,
            max_bytes=ctx.settings.runtime_journal_max_bytes,
            queue_capacity=ctx.settings.runtime_journal_queue_capacity,
            sources=ctx.settings.runtime_journal_sources,
            masker=ctx.masker,
            run_id=ctx.run_id,
            sampler=_request_sampler(ctx.settings),
        )
        ctx.capture.hooks.register(journal)
        if ctx.capture.exceptions is not None:
            ctx.capture.exceptions.journal, ctx.capture.exceptions.context_id = journal, ctx.context_id
        if isinstance(ctx.capture.transactions, TransactionRecorder):
            ctx.capture.transactions.attach_journal(journal, ctx)
        self._arm_sensors(ctx, journal)
        if journal.accepts(OUTBOUND_SOURCE):
            outbound = ctx.capture.outbound = OutboundRecorder(ctx)
            ctx.capture.hooks.register(outbound)
            ctx.capture.attachers.append(outbound.attach)
        return journal

    def _attach_gc_pauses(self, ctx: SharpitContext, journal: RuntimeJournal | None) -> None:
        """Only with the middleware in place: a pause is read at the end of a recorded request."""
        if journal is not None and journal.accepts(gc_pauses.SOURCE) and journal.accepts("http"):
            ctx.capture.gc_pauses = gc_pauses.GcPauses()
            self.add_lane(ctx, HOOK_GC_PAUSES, ctx.capture.gc_pauses.attach)
            self._run_attachers(ctx, HOOK_GC_PAUSES)

    def attach_at_install(self, app: Any, ctx: SharpitContext) -> None:
        if self.app is not None:
            return
        self.app = app
        self._context = ctx
        journal = self._attach_journal(ctx)
        self.on_security_event = attach_security_logs(ctx)  # B-security-logs: buffer, context, 401/403 hook
        store = ctx.capture.exceptions
        if _needs_log_handler(ctx, journal):
            self.log_handler = SharpitLogHandler(
                ctx.masker, ctx.capture.log_tail, application=lambda: application_family(ctx)
            )
            self.log_handler.journal, self.log_handler.context_id = journal, ctx.context_id
            if store is not None:
                self.log_handler.on_exc_info = lambda record: capture_exceptions.record_logged(store, record, ctx)
            self._attach_non_propagating()  # root waits for the end of startup, so the app's basicConfig() works
        self._register_installed(ctx)
        self._add_actions(ctx)
        self._wrap_handlers(ctx)  # step 2 (spec §6.1), before the middleware: a too-late install still wraps
        self._attach_sql(ctx)  # steps 4a/4b: listeners trace outside requests too, so a too-late install still traces
        self._run_attachers(ctx)
        if not any(_panel_enabled(ctx, p) for p in CAPTURE_PANELS):
            if journal is not None and journal.accepts("http"):
                journal.mark_http_suspended()  # no middleware: the source is enabled but records no request
            return
        try:
            app.add_middleware(CaptureMiddleware, ctx=ctx)
        except RuntimeError:  # Starlette refuses once the middleware stack is built
            logger.warning("%s", CAPTURE_TOO_LATE)
            self.capture_too_late = True
            if ctx.capture.exchanges is not None:
                ctx.capture.exchanges.unavailable_reason = CAPTURE_TOO_LATE_REASON
            if store is not None:
                store.unavailable_reason = CAPTURE_TOO_LATE_REASON
            return
        self.middleware_added = True
        exchanges = ctx.capture.exchanges
        self._register(ctx, HOOK_CAPTURE_MIDDLEWARE, exchanges.clear if exchanges is not None else _nothing)
        self._attach_gc_pauses(ctx, journal)

    def _arm_sensors(self, ctx: SharpitContext, journal: RuntimeJournal) -> None:
        arm_sensors(
            ctx,
            journal,
            owner=sink_ownership.owner,
            exchanges_enabled=lambda: _panel_enabled(ctx, "http-exchanges"),
        )

    def _wrap_handlers(self, ctx: SharpitContext) -> None:
        store = ctx.capture.exceptions
        handlers = getattr(self.app, "exception_handlers", None)
        if capture_exceptions.HOOK_EXCEPTION_HANDLERS in self.suspended_hooks:
            return
        if (
            store is not None
            and isinstance(handlers, dict)
            and not isinstance(handlers, capture_exceptions.WrappingHandlers)
        ):
            self.app.exception_handlers = capture_exceptions.WrappingHandlers(
                cast("dict[Any, Any]", handlers), self, store
            )

    def on_startup(self, ctx: SharpitContext) -> None:
        self._context = ctx
        self.detached = False
        if ctx.capture.sensors is not None:
            ctx.capture.sensors.attach()  # a shutdown unbound them; the hook itself stayed, inert
        self._wrap_handlers(ctx)  # again after a shutdown restored the plain dict
        self._first_run(ctx)
        self._attach_logging()  # after the host's startup: its basicConfig()/dictConfig() has run
        self._attach_sql(ctx)  # the lifespan may have imported SQLAlchemy, or a shutdown removed the listeners
        self._run_attachers(ctx)  # likewise for the lanes' hooks
        if (gate := dispatch.runtime_gate()) is not None:
            gate.started(ctx)

    def on_first_request(self, ctx: SharpitContext) -> None:
        self._first_run(ctx)
        self._attach_logging()
        self._attach_sql(ctx)  # no lifespan: the first request is the last chance to find SQLAlchemy imported
        self._run_attachers(ctx)

    def detach(self, ctx: SharpitContext) -> None:
        if not self.detached and (gate := dispatch.runtime_gate()) is not None:
            gate.stopping(ctx)  # its reports say "disabled" once the sensors are detached
        _keep_sql_sources(ctx)
        sqla.remove(ctx)
        sqlite.detach(sqlite_holder(ctx))
        capture_exceptions.unwrap_exception_handlers(self.app)
        self._detach_logging()
        teardowns = ctx.capture.teardowns
        while teardowns:  # lanes' listener/processor removers (R17): newest first, once each, a failure stops none
            try:
                teardowns.pop()()
            except Exception as exc:  # noqa: BLE001
                self.hook_failed("teardown", exc)
        if ctx.capture.sensors is not None:
            ctx.capture.sensors.detach()  # the audit hook stays installed, inert: it cannot be removed
        self._armed.clear()  # the next startup re-runs every attacher
        self._removers.clear()
        self.detached = True

    def suspend_hook(self, name: str) -> None:
        """Detach the one hook ``name`` (or switch it to its pass-through); idempotent, kept across restarts."""
        if name in self.suspended_hooks or self._context is None:
            return
        self.suspended_hooks.add(name)
        if name == HOOK_CAPTURE_MIDDLEWARE and self._context.capture.journal is not None:
            self._context.capture.journal.mark_http_suspended()
        self._actions.get(name, (_nothing, _nothing))[0]()

    def resume_hook(self, name: str) -> None:
        """Re-attach the one hook ``name``; while shut down or uninstalled, the next startup attaches it."""
        if name not in self.suspended_hooks or self._context is None:
            return
        self.suspended_hooks.discard(name)
        self._context.capture.suspended_sources.discard(name)  # a lane's mark (``_suspend_lane``), even while detached
        if not self.detached:
            self._actions.get(name, (_nothing, _nothing))[1]()

    def _add_actions(self, ctx: SharpitContext) -> None:
        """``(suspend, resume)`` for each install-time registry entry, built once (``add_lane`` adds each lane's). The
        middleware and the security hook read ``suspended_hooks`` at their call sites; a lane (de)arms only itself."""
        self._actions |= {
            HOOK_CAPTURE_MIDDLEWARE: (_nothing, _nothing),
            HOOK_SECURITY_LOG: (_nothing, _nothing),
            capture_exceptions.HOOK_EXCEPTION_HANDLERS: (
                lambda: capture_exceptions.unwrap_exception_handlers(self.app),
                lambda: self._wrap_handlers(ctx),
            ),
            HOOK_LOG_HANDLER: (self._detach_logging, self._attach_logging),
            HOOK_SQLA_LISTENERS: (lambda: self._suspend_sqla(ctx), lambda: self._attach_sqla(ctx)),
            HOOK_SQLITE_LISTENERS: (lambda: self._suspend_sqlite(ctx), lambda: self._attach_sqlite(ctx)),
        }

    def _suspend_sqla(self, ctx: SharpitContext) -> None:
        ctx.capture.suspended_sources.add("sqlalchemy")
        _keep_sql_sources(ctx)
        sqla.remove(ctx)
        if self.detached:  # shut down: nothing routes here until the next startup
            return
        if _sqlite_traced(ctx) and HOOK_SQLITE_LISTENERS not in self.suspended_hooks:
            dispatch.add_context(ctx)  # raw sqlite3 still routes here

    def _suspend_sqlite(self, ctx: SharpitContext) -> None:
        ctx.capture.suspended_sources.add("sqlite3")  # connections opened before stay patched: stop routing them
        _keep_sql_sources(ctx)
        sqlite.detach(sqlite_holder(ctx))
        if HOOK_SQLA_LISTENERS in self.suspended_hooks:
            dispatch.remove_context(ctx)

    def _suspend_lane(self, ctx: SharpitContext, name: str) -> None:
        ctx.capture.suspended_sources.add(name)  # shared listeners another context keeps must not route here either
        self._disarm_lane(ctx, name)

    def _disarm_lane(self, ctx: SharpitContext, name: str) -> None:
        for attacher in ctx.capture.attachers:
            if self._lane_of.get(id(attacher)) == name:
                self._disarm(ctx, attacher)

    def _disarm(self, ctx: SharpitContext, attacher: object) -> None:
        self._armed.discard(id(attacher))
        remover = self._removers.pop(id(attacher), None)
        if remover is None:
            return
        with contextlib.suppress(ValueError):
            ctx.capture.teardowns.remove(remover)
        try:
            remover()
        except Exception as exc:  # noqa: BLE001
            self.hook_failed("teardown", exc)

    def _run_attachers(self, ctx: SharpitContext, lane: str | None = None) -> None:
        """Run each lane attacher (or only ``lane``'s) not yet armed nor suspended; a remover arms it, ``None`` leaves
        it for the next chance."""
        for attacher in ctx.capture.attachers:
            name = self._lane_of.get(id(attacher))
            if id(attacher) in self._armed or name in self.suspended_hooks or (lane is not None and name != lane):
                continue
            try:
                remover = attacher()
            except Exception as exc:  # noqa: BLE001 - the host's startup never fails on sharpit
                self.hook_failed("attacher", exc)
                continue
            if remover is not None:
                self._armed.add(id(attacher))
                self._removers[id(attacher)] = remover
                ctx.capture.teardowns.append(remover)

    def _attach_sql(self, ctx: SharpitContext) -> None:
        """Step 4a (engine discovery) when a database panel is enabled, 4b (statements) when tracing is on."""
        self._attach_sqla(ctx)
        self._attach_sqlite(ctx)

    def _attach_sqla(self, ctx: SharpitContext) -> None:
        if HOOK_SQLA_LISTENERS in self.suspended_hooks:
            return
        ctx.capture.suspended_sources.discard("sqlalchemy")
        try:
            discovery = any(_panel_enabled(ctx, p) for p in sqla.DISCOVERY_PANELS)
            sqla.add(ctx, statements=ctx.capture.sql_trace is not None, discovery=discovery)
        except Exception as exc:  # noqa: BLE001 - the host's startup never fails on sharpit
            self.hook_failed("sql listeners", exc)

    def _attach_sqlite(self, ctx: SharpitContext) -> None:
        if not _sqlite_traced(ctx) or HOOK_SQLITE_LISTENERS in self.suspended_hooks:
            return
        ctx.capture.suspended_sources.discard("sqlite3")
        try:
            dispatch.add_context(ctx)  # raw sqlite3 needs no SQLAlchemy: route its statements here too
            sqlite.attach(sqlite_holder(ctx), exact=ctx.settings.agent_security_sinks_request_values)
        except Exception as exc:  # noqa: BLE001 - the host's startup never fails on sharpit
            self.hook_failed("sql listeners", exc)

    def log_handler_on_root(self) -> bool:
        return self.log_handler is not None and self.log_handler in logging.root.handlers

    def _detach_logging(self) -> None:
        if self.log_handler is not None:
            for attached in self.log_attached:
                attached.removeHandler(self.log_handler)
        self.log_attached.clear()

    def _attach(self, target: logging.Logger) -> None:
        assert self.log_handler is not None  # noqa: S101 - narrows the type; set before any attach
        if self.log_handler not in target.handlers:
            target.addHandler(self.log_handler)
        if target not in self.log_attached:
            self.log_attached.append(target)

    def _attach_non_propagating(self) -> None:
        """Loggers that never reach root but print somewhere (uvicorn's ``uvicorn`` and ``uvicorn.access``)."""
        for name, candidate in list(logging.root.manager.loggerDict.items()):  # NOSONAR - snapshot copy
            own = name == "sharpit" or name.startswith("sharpit.")
            if isinstance(candidate, logging.Logger) and not candidate.propagate and candidate.handlers and not own:
                self._attach(candidate)

    def _attach_logging(self) -> None:
        if self.log_handler is not None and HOOK_LOG_HANDLER not in self.suspended_hooks:
            self._attach(logging.root)
            self._attach_non_propagating()  # again: uvicorn's dictConfig after install() dropped the handler

    def _first_run(self, ctx: SharpitContext) -> None:
        if self.started:
            return
        self.started = True
        if ctx.capture.loop is None:
            with contextlib.suppress(RuntimeError):  # no running loop: a later startup or request fills it
                ctx.capture.loop = asyncio.get_running_loop()
        if several_workers(os.environ, sys.argv):  # once: started is never reset
            logger.warning("%s", SEVERAL_WORKERS)
        stack = getattr(self.app, "user_middleware", None) or ()
        if self.middleware_added and stack and stack[0].cls is not CaptureMiddleware:
            outer = getattr(stack[0].cls, "__name__", repr(stack[0].cls))
            logger.warning(
                "sharpit request capture misses requests that %s answers itself: it was added after "
                "sharpit.install(app). Call sharpit.install(app) last, after every add_middleware().",
                outer,
            )

    def hook_failed(self, hook: str, exc: BaseException) -> None:
        """One warning per hook name; the exception text is not logged (it may carry request data)."""
        if hook not in self._warned:
            self._warned.add(hook)
            logger.warning("sharpit capture hook %s failed (%s); capture continues", hook, type(exc).__name__)


class CaptureMiddleware:
    def __init__(self, app: ASGIApp, ctx: SharpitContext) -> None:
        self.app = app
        self.ctx = ctx
        settings = ctx.settings
        self._request_id_header_enabled = (
            settings.http_exchanges_expose_request_id_header
            and panel_is_implemented("http-exchanges")
            and settings.panels["http-exchanges"].enabled
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        wiring = wiring_of(self.ctx)
        # only sharpit's probe may carry the header (spec §7.11); removed before any fallible step, so no failure path
        # passes a client's copy on to the host
        strip_failed = False
        try:
            extensions: dict[str, Any] = scope.get("extensions") or {}
            if not extensions.get(PROBE_EXTENSION) and any(k == PROBE_HEADER for k, _ in scope.get("headers", ())):
                scope = {
                    **scope,
                    "headers": [h for h in scope.get("headers", ()) if not _is_probe_header_entry(h)],
                }
        except Exception as exc:  # noqa: BLE001
            if wiring is not None:
                wiring.hook_failed(REQUEST_START, exc)
            _lose_http(self.ctx)
            try:
                headers = scope.get("headers")
                if headers:
                    scope = {
                        **scope,
                        "headers": [h for h in headers if not _is_probe_header_entry(h)],
                    }
            except Exception:  # noqa: S110 - best-effort defensive probe strip
                pass
            strip_failed = True
        if strip_failed:
            await self.app(scope, receive, send)
            return

        if wiring is None or wiring.detached or HOOK_CAPTURE_MIDDLEWARE in wiring.suspended_hooks:
            _miss_request_sensors(self.ctx, scope)
            await self.app(scope, receive, send)
            return
        # the loop serving the host now runs the MCP/CLI scan; a trio host has none, so the old loop stays
        with contextlib.suppress(RuntimeError):
            self.ctx.capture.loop = asyncio.get_running_loop()
        buffer = self.ctx.capture.exchanges
        if under(path := route_path(scope), self.ctx.settings.path):  # sharpit's own traffic: counted, never captured
            try:
                if not wiring.started:  # server without lifespan: the first request still runs startup attachers once
                    wiring.on_first_request(self.ctx)
                if buffer is not None:
                    buffer.count_hidden_self()
            except Exception as exc:  # noqa: BLE001
                wiring.hook_failed(REQUEST_START, exc)
            await self.app(scope, receive, send)
            return

        try:  # setup only: the application is called outside it, once, whatever happens here
            if not wiring.started:
                wiring.on_first_request(self.ctx)
            # host traffic only: sharpit's own routes never wrap mail (above only runs attachers once when unstarted)
            ensure_mail_wrapped()
            _start_request_sensors(self.ctx)
            started_epoch_ns = time.time_ns()
            root_path = scope.get("root_path", "")
            info = RequestInfo(
                new_request_id(),
                self.ctx.context_id,
                scope["method"],
                self.ctx.masker.mask_request_path(scope["path"]),
                None,
                time.perf_counter_ns(),
                None,
                scope=scope,
                template=partial(capture_exceptions.route_template, scope, root_path, wiring.app, self.ctx.masker),
            )
            journal = self.ctx.capture.journal
            info.sampled = journal is None or journal.sampler is None or _sampled(journal, scope, path)
        except Exception as exc:  # noqa: BLE001 - a capture failure never changes the host's response
            wiring.hook_failed(REQUEST_START, exc)
            _lose_http(self.ctx)
        else:
            sqla.note_request_captured()

            status: int | None = None
            response_headers: list[tuple[bytes, bytes]] = []
            size = 0
            end_ns: int | None = None
            dep_exit_ns: int | None = None
            answered_exc: object = None  # being handled when the response ended: it came first
            exits: object = None  # the stack that runs the exits of the ``yield`` dependencies
            disconnected = client_left = False  # client_left: before the answer was whole

            def _mark_dep_exit(_exc_type: object, _exc: object, _exc_tb: object) -> None:
                nonlocal dep_exit_ns
                try:  # it runs among the application's own exits
                    dep_exit_ns = time.perf_counter_ns()
                except Exception as exc:  # noqa: BLE001
                    wiring.hook_failed("response", exc)

            async def capture_receive() -> Message:
                nonlocal disconnected, client_left
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnected = True
                    client_left = client_left or end_ns is None
                return message

            async def capture_send(message: Message) -> None:
                nonlocal status, response_headers, size, end_ns, answered_exc, exits
                final_body = False
                try:
                    kind = message["type"]
                    if kind == "http.response.start":
                        raw_headers = message.get("headers", ())
                        response_headers = list(cast("Iterable[tuple[bytes, bytes]]", raw_headers))
                        if not isinstance(raw_headers, list):
                            message = {**message, "headers": response_headers}
                        original_message = message
                        if self._request_id_header_enabled:
                            try:
                                message = with_request_id_header(self.ctx, scope, message, info, response_headers)
                            except Exception as exc:  # noqa: BLE001 - optional response decoration cannot alter host output
                                wiring.hook_failed("request id response header", exc)
                        status = message["status"]
                        if message is not original_message:
                            response_headers = message["headers"]
                    elif kind == "http.response.body":
                        size += len(message.get("body", b""))
                        final_body = not message.get("more_body", False)
                except Exception as exc:  # noqa: BLE001
                    wiring.hook_failed("response", exc)
                await send(message)  # every chunk goes out as it comes: nothing is buffered
                if final_body and end_ns is None:
                    try:
                        end_ns = time.perf_counter_ns()
                        answered_exc = sys.exception()
                        exits = _watch_dependency_exit(scope, _mark_dep_exit)
                    except Exception as exc:  # noqa: BLE001
                        wiring.hook_failed("response", exc)

            token = REQUEST.set(info)
            failed = cancelled = False
            raised: Exception | None = None
            try:
                await self.app(scope, capture_receive, capture_send)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as exc:
                failed, raised = True, exc
                if (sink := dispatch.session_sink()) is not None and not capture_exceptions.validation_error(exc):
                    sink.on_escaped(exc)
                raise
            finally:
                sent = cast("int | None", status)  # set by capture_send; pyright cannot see the closure
                security = None if HOOK_SECURITY_LOG in wiring.suspended_hooks else wiring.on_security_event
                if sent in (401, 403) and security is not None:  # before reset: REQUEST names it (R12)
                    try:
                        security(scope, sent)
                    except Exception as exc:  # noqa: BLE001
                        wiring.hook_failed("security event", exc)
                REQUEST.reset(token)
                try:
                    call_ended_ns = time.perf_counter_ns()
                    response_ended_ns = None if (end_ns is None or client_left) else end_ns
                    dep_exit = cast("int | None", dep_exit_ns)  # set by _mark_dep_exit; pyright cannot see the closure
                    finished = end_ns or call_ended_ns
                    info.finished_ns = finished
                    info.response_ended_ns = response_ended_ns
                    info.call_ended_ns = call_ended_ns
                    info.dependency_exit_ns = dep_exit
                    # an error middleware answers an exception and raises it again: that one came before the response.
                    # Sent from another task only Starlette's own is recognised, so none is claimed after a 5xx.
                    if (
                        raised is not None
                        and response_ended_ns
                        and raised is not cast("object", answered_exc)
                        and (sent or 500) < 500
                        and not _passed(raised, _ANSWER_ERROR, "response_started", False)
                    ):
                        info.after_response_error = failure_class(raised)
                        info.after_response_error_origin = (
                            ORIGIN_YIELD_DEPENDENCY
                            if (ran := cast("object", exits)) is not None and _passed(raised, _RUN_EXITS, "self", ran)
                            else ORIGIN_BACKGROUND_TASK
                        )
                    answered_exc = None  # its traceback holds this frame
                    info.call_returned = True  # dependency teardown and background tasks ran before this line
                    if info.orm_sessions:
                        with _request_end_guard(wiring):
                            sqla.publish_request(self.ctx, info)
                    with _request_end_guard(wiring):
                        _end_request_sensors(self.ctx, info.id)
                        info.endpoint = capture_exceptions.endpoint_name(scope.get("endpoint"))
                    store = self.ctx.capture.exceptions
                    if store is not None:
                        try:
                            if raised is not None:
                                with _request_end_guard(wiring):
                                    capture_exceptions.record_exception(
                                        store,
                                        raised,
                                        "request",
                                        info,
                                        threading.current_thread().name,
                                        self.ctx,
                                        wiring.app,
                                    )
                        finally:
                            with _request_end_guard(wiring):
                                store.forget_request(info.id)
                    recorded, error = _outcome(status, failed, cancelled, disconnected)
                    journal = self.ctx.capture.journal
                    template = (
                        None
                        if buffer is None and journal is None
                        else capture_exceptions.route_template(scope, root_path, wiring.app, self.ctx.masker)
                    )
                    no_route = template is None and capture_exceptions.no_route(scope, recorded)
                    duration_ms = (finished - info.started_ns) // 1_000_000
                    flagged = journal is not None and (
                        failed_or_slow(recorded, duration_ms, self.ctx.settings.activity_request_slow_threshold_ms)
                        or (not info.sampled and (failed or cancelled or client_left))
                    )
                    if (
                        journal is not None
                        and not (info.sampled or flagged or info.rescued)
                        and not journal.paused  # its row is kept then, as a sampled request's is
                        and b"text/event-stream" not in _header(response_headers, b"content-type")
                    ):
                        with _request_end_guard(wiring, self.ctx):
                            journal.count_unsampled(
                                info.method,
                                template,
                                recorded,
                                finished - info.started_ns,
                                started_epoch_ns // 1_000_000,
                                no_route,
                                request_id=info.id,
                            )
                        buffer = journal = None  # counted: no row and no event
                    if buffer is not None:
                        with _request_end_guard(wiring):  # a failing row must not lose the journal event
                            buffer.add(
                                exchange_row(
                                    self.ctx.masker,
                                    request_id=info.id,
                                    started_epoch_ns=started_epoch_ns,
                                    method=info.method,
                                    path=scope["path"],
                                    query_string=scope.get("query_string", b""),
                                    status=recorded,
                                    duration_ms=duration_ms,
                                    size=size,
                                    client=scope.get("client"),
                                    user=scope.get("user"),
                                    request_headers=scope["headers"],
                                    response_headers=response_headers,
                                    error=error,
                                    endpoint=info.endpoint,
                                    finished_epoch_ns=started_epoch_ns + finished - info.started_ns,
                                    route=template,
                                    sampled=info.sampled,
                                )
                            )
                    if journal is not None:
                        with _request_end_guard(wiring, self.ctx):
                            event = http_event(info, scope["headers"], started_epoch_ns, recorded, template, no_route)
                            with _request_end_guard(wiring):  # a failure here must not lose the request's event
                                _note_gc_pauses(self.ctx, journal, event)
                            journal.offer_flat(event, flagged=flagged)
                            decide_failed(info, failed or cancelled or client_left or (recorded or 0) >= 500)
                # a failure here comes before the journal offer, the last step: that completion is lost
                except Exception as exc:  # noqa: BLE001
                    wiring.hook_failed("request end", exc)
                    _lose_http(self.ctx)
            return

        await self.app(scope, receive, send)
