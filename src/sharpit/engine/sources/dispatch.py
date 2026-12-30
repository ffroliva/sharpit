"""The one SQL event path (spec 0.3.0 §8.1): sources emit, console contexts and the test-session sink receive."""

from __future__ import annotations

import logging
import threading
import time
import weakref

# listed in ``asyncio.events.__all__``; the public function raises in a thread without a loop, which costs more
from asyncio import _get_running_loop  # pyright: ignore[reportPrivateUsage]
from collections.abc import Sized
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from sharpit.engine import otel
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, TEST, RequestInfo, children_wanted
from sharpit.engine.capture.journal import SCALAR_BYTES
from sharpit.engine.capture.journal_events import ON_EVENT_LOOP
from sharpit.engine.capture.sqltrace import call_site, category_of, known_rowcount
from sharpit.engine.context import application_family
from sharpit.engine.sqla.dialect_source import event_dialect
from sharpit.engine.sqltext import Dialect

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.sqltrace import SqlTraceRecorder
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.sensors.sinks.matcher import SinkMatcher
    from sharpit.engine.sqltext import Effect
    from sharpit.engine.testsession.gate_apps import RuntimeGate


class SqlEvent(NamedTuple):
    # a NamedTuple, not a dataclass: it is built once per statement (~0.06 µs against ~2.3 µs)
    source: str  # "sqlalchemy" | "sqlite3"
    sql: str  # placeholder SQL, never expanded
    parameters: object  # passed to the recorder for masking; the session sink drops it
    executemany: bool
    batch_size: int | None
    started_ns: int
    duration_ns: int
    rowcount: int
    error: BaseException | None
    connection_id: str | None
    engine: object | None  # SQLAlchemy only, for the "held by" routing rule
    dialect: Dialect  # what the source knows it talks to: ``normalize`` reads ``#``, ``"..."`` and ``0x`` by it


logger = logging.getLogger("sharpit")

type TestTag = tuple[str, int, str]


class SessionSink(Protocol):
    def on_sql(self, event: SqlEvent, test: TestTag | None) -> None: ...
    def on_exception(self, exc: BaseException, source: str, test: TestTag | None) -> None: ...
    def on_escaped(self, exc: BaseException) -> None: ...
    def register_app(self, app: object) -> None: ...


_lock = threading.Lock()
_contexts: weakref.WeakValueDictionary[str, SharpitContext] = weakref.WeakValueDictionary()
# every installation, also one that is switched off or routes no SQL; the application alone keeps it alive
_installations: weakref.WeakValueDictionary[str, SharpitContext] = weakref.WeakValueDictionary()
_installs = 0
# what emit reads per statement: a plain tuple, refreshed on every change (iterating the dict is slow)
_refs: tuple[weakref.ref[SharpitContext], ...] = ()
_sink: SessionSink | None = None
_drivers: set[str] = set()
_warned = False


def routing_failed(exc: BaseException) -> None:
    """A statement may have passed uncompared, and whose it was is not known: a gap for every context."""
    global _warned  # noqa: PLW0603 - one warning per process for a failure before any context is known
    for ref in _refs:
        if (ctx := ref()) is not None and (matcher := ctx.capture.sink_matcher) is not None:
            matcher.failed()
    if not _warned:
        _warned = True
        logger.warning("sharpit SQL listener failed (%s); queries are unaffected", type(exc).__name__)


def _context_failed(ctx: SharpitContext, exc: BaseException, hook: str = "sql statement") -> None:
    wiring = ctx.capture.wiring
    if wiring is not None:
        wiring.hook_failed(hook, exc)
    else:
        routing_failed(exc)


def _targets(engine: object | None) -> list[SharpitContext]:
    """In a request: its own context only. Outside: the contexts holding the engine, else the only context."""
    info = REQUEST.get()
    if info is not None:
        own = info.context_id
        return [c for r in _refs if (c := r()) is not None and c.context_id == own]
    contexts = [c for r in _refs if (c := r()) is not None]
    if len(contexts) <= 1:
        return contexts
    held = (
        [c for c in contexts if c.capture.engine_registry is not None and c.capture.engine_registry.holds(engine)]
        if engine is not None
        else []
    )
    return held


def _raw_sqlite_seen() -> None:
    info = REQUEST.get()
    for ref in _refs:
        ctx = ref()
        if (
            ctx is not None
            and ctx.settings.sql_trace_sqlite3_enabled
            and (info is None or ctx.context_id == info.context_id)
        ):
            ctx.capture.raw_sqlite_seen = True


def _records(ctx: SharpitContext, source: str) -> bool:
    """Recording, or paused while the journal records sql (BootUI SqlTraceRecorder.java:730-731)."""
    recorder = ctx.capture.sql_trace
    return (
        recorder is not None
        and source not in ctx.capture.suspended_sources
        and (recorder.recording or (ctx.capture.journal is not None and ctx.capture.journal.accepts("sql")))
    )


def _pool_targets(pool: object) -> list[SharpitContext]:
    """``_targets`` for a pool: the contexts whose engines own it. Not shared with ``_targets``: that one runs per
    statement and takes no extra call (+0.2 µs measured), so the two routes stay apart."""
    contexts = [c for r in _refs if (c := r()) is not None]
    info = REQUEST.get()
    if info is not None:
        return [c for c in contexts if c.context_id == info.context_id]
    held = [
        c
        for c in contexts
        if c.capture.engine_registry is not None and c.capture.engine_registry.name_of_pool(pool) is not None
    ]
    return held or (contexts if len(contexts) == 1 else [])


def connection_targets(pool: object, source: str) -> list[SharpitContext]:
    """The contexts that journal a connection checked out of ``pool``, routed as a statement is (a request's own
    context, else the contexts whose engines own the pool, else the only one); each has a SQL recorder, a journal that
    records ``source`` and does not suspend SQLAlchemy. The panel's pause does not gate them (BootUI
    ``checkoutConnection``: logical connections only feed the journal)."""
    return [
        c
        for c in _pool_targets(pool)
        if c.capture.sql_trace is not None
        and c.capture.journal is not None
        and c.capture.journal.accepts(source)
        and "sqlalchemy" not in c.capture.suspended_sources
    ]


def recording(engine: object | None, source: str = "sqlalchemy") -> list[SharpitContext]:
    """The contexts a statement from ``source`` is recorded by: routed, recording, and (sqlite3) switched on.

    Each routed context with the source on learns, once, that a database of ``source`` is in use there
    (``sql_delivered``), before the pause and suspend filters: a paused or suspended capture still has its database."""
    raw_sqlite = source == "sqlite3"
    if raw_sqlite:
        _raw_sqlite_seen()
    recording_contexts: list[SharpitContext] = []
    for c in _targets(engine):
        if raw_sqlite and not c.settings.sql_trace_sqlite3_enabled:
            continue
        capture = c.capture
        if source not in capture.sql_delivered:
            capture.sql_delivered.add(source)
        recorder = capture.sql_trace
        if recorder is None:
            continue
        # inline, here and in ``_record``: a capture that records takes no call to say so
        recording_now = recorder.recording and source not in capture.suspended_sources
        if recording_now or _records(c, source) or capture.sink_matcher is not None:
            recording_contexts.append(c)
    return recording_contexts


_SQL_KEYS = (
    "source", "sql", "traceId", "requestId", "thread", "durationNanos", "startedAt", "dataSource", "failed", "phase",
    "completedNanos", "codePathStamp", "provenance", "batchSize", "callSite", "rowCount", "sqlEffect",
    ON_EVENT_LOOP,
)  # fmt: skip
# every key's length, the two constant texts ("sql", "EXECUTION") and the ten scalar fields (``phase`` is always
# None): what ``_flat`` charges
_SQL_EVENT_BYTES = sum(map(len, _SQL_KEYS)) + len("sql") + len("EXECUTION") + 10 * SCALAR_BYTES


# the drivers that hold a SELECT's whole result when the statement ends, so ``rowcount`` is the rows it returned
_BUFFERING_DRIVERS = frozenset({"asyncpg", "psycopg", "pymysql"})


def _row_count(event: SqlEvent, dialect: object) -> int | None:
    """``SqlPayload.rowCount`` for a SELECT; None when unknown, never 0 (another driver may say 0 before a fetch)."""
    if getattr(dialect, "driver", None) not in _BUFFERING_DRIVERS:
        return None
    if event.error is not None or event.executemany or category_of(event.sql) != "SELECT":
        return None
    return known_rowcount(event.rowcount)


def _batch(event: SqlEvent) -> int:
    """``SqlPayload.batchSize``: 1 for an ordinary execution, N for a batch, 0 for a batch of unknown size (a one-shot
    generator), never read as unbatched (BootUI ``SqlTraceRecorder.recordNanos``)."""
    if not event.executemany:
        return 1
    if event.batch_size is not None:
        return max(event.batch_size, 1)
    return max(len(event.parameters), 1) if isinstance(event.parameters, Sized) else 0


def _on_event_loop(ctx: SharpitContext, event: SqlEvent, dialect: Any) -> bool | None:
    """Whether the statement held the event loop that serves ``ctx``'s application, asked on the statement's thread.

    None when not known: the asyncio loop that serves the application is not known yet (a trio host has none) or is
    one that an earlier server ended, the dialect does not say whether it is asynchronous, or the thread runs another
    loop, which may serve nobody (``asyncio.run`` in a worker thread)."""
    serving = ctx.capture.loop
    if serving is None:
        return None
    running = _get_running_loop()
    if running is None:
        return False if serving.is_running() else None
    if dialect is None:
        is_async = False if event.source == "sqlite3" else None
    else:
        try:  # a plain attribute costs less than ``getattr`` with a default or a cache by engine
            is_async = dialect.is_async
        except AttributeError:
            is_async = None
    # an asynchronous driver raises its events on the loop's thread too (greenlet), but waits without holding it
    if is_async is True:
        return False
    return True if is_async is False and running is serving else None


def _journal_event(
    ctx: SharpitContext,
    recorder: SqlTraceRecorder,
    event: SqlEvent,
    text: str,
    info: RequestInfo | None,
    thread: str,
    site: str | None,
    effect: Effect,
) -> tuple[dict[str, str | int | bool | None], int, int]:
    """BootUI's ``sql`` journal event (``SqlPayload`` and its envelope), its charged size and its loss start (what the
    journal's ``_lost_start`` would read: its start if it names a unit of work, else 0), computed here per statement
    instead of by walking the event: the literal-free text, never a parameter.

    ``phase`` is None: BootUI's ``RequestPhase`` (FILTERS/HANDLER/RESPONSE) has no sharpit source, and outside a request
    it is null, so the lifespan's STARTUP/SHUTDOWN is not carried.

    ``sqlEffect`` (no BootUI counterpart, which judges the text): ``read``, ``write`` or ``unknown``, judged on the raw
    statement (``sqltext.effect``). The text cannot prove it: it has no comments, though MySQL runs what stands in
    ``/*! */``, its literals and names can be ``?``, and it can be cut."""
    _, _, _, executemany, _, started_ns, duration_ns, _, error, _, engine, _ = event  # one read, not one per field
    trace_id = otel.current_trace_id()
    request_id = info.id if info is not None and info.context_id == ctx.context_id else None
    site = site if recorder.capture_call_site else None
    started_at = time.time_ns() // 1_000_000 - duration_ns // 1_000_000
    dialect = getattr(engine, "dialect", None)  # read once, for the two fields that ask it
    record: dict[str, str | int | bool | None] = {
        "source": "sql",
        "sql": text,
        "traceId": trace_id,
        "requestId": request_id,
        "thread": thread,
        "durationNanos": duration_ns,
        "startedAt": started_at,
        "dataSource": None,
        "failed": error is not None,
        "phase": None,
        # the statement's end on the perf_counter clock, before any recording work (SqlTraceRecorder.java:738)
        "completedNanos": started_ns + duration_ns,
        "codePathStamp": 0,
        "provenance": "EXECUTION",
        "batchSize": _batch(event) if executemany else 1,
        "callSite": site,
        "rowCount": _row_count(event, dialect) if getattr(dialect, "driver", None) in _BUFFERING_DRIVERS else None,
        "sqlEffect": effect,
        ON_EVENT_LOOP: None if ctx.capture.loop is None else _on_event_loop(ctx, event, dialect),
    }
    size = (
        _SQL_EVENT_BYTES
        + len(text)
        + len(effect)
        + len(thread)
        + (SCALAR_BYTES if trace_id is None else len(trace_id))
        + (SCALAR_BYTES if request_id is None else len(request_id))
        + (SCALAR_BYTES if site is None else len(site))
    )
    return record, size, started_at if request_id is not None or trace_id is not None else 0


def _check_sql_sinks(
    matcher: SinkMatcher, ctx: SharpitContext, event: SqlEvent, dialect: Dialect, info: RequestInfo
) -> None:
    try:
        matcher.check_sql(event.sql, dialect, info)
    except Exception as exc:  # noqa: BLE001
        matcher.failed()
        _context_failed(ctx, exc, "security-sinks")


def _kept(ctx: SharpitContext, event: SqlEvent, info: RequestInfo) -> bool:
    """Whether ``ctx`` records a statement of a request that is not sampled (BootUI ``SqlTraceRecorder.capture``)."""
    recorder = ctx.capture.sql_trace
    if recorder is None:
        return False
    if children_wanted(info, event.error is not None or recorder.slow_held(event.duration_ns)):
        return True
    if (matcher := ctx.capture.sink_matcher) is not None:
        matcher.skipped(info)
    return False


def _record(  # NOSONAR - per-statement hot path; splitting shifts call_site's fixed frame depth or adds a call
    event: SqlEvent, targets: list[SharpitContext]
) -> None:
    info = REQUEST.get()
    if info is not None and not info.sampled:  # inline: a statement of a sampled request takes no extra call
        targets = [ctx for ctx in targets if _kept(ctx, event, info)]
    source, sql, parameters, executemany, batch_size, _, duration_ns, rowcount, error, connection_id, _, _ = event
    site = None  # looked up once, for the first context that shows it
    thread = threading.current_thread().name
    for ctx in targets:
        capture = ctx.capture
        recorder = capture.sql_trace
        if recorder is None:
            continue
        try:
            dialect = event_dialect(event, lambda ctx=ctx: application_family(ctx))
            if info is not None and (matcher := capture.sink_matcher) is not None:
                _check_sql_sinks(matcher, ctx, event, dialect, info)
            # asked again: it may have been paused or suspended since the statement was routed
            recording_now = recorder.recording and source not in capture.suspended_sources
            if not recording_now and not _records(ctx, source):
                continue
            site = site or (call_site(None) if recorder.capture_call_site else None)
            if recorder.recording:
                text = recorder.record(
                    sql,
                    duration_ns=duration_ns,
                    thread=thread,
                    connection_id=connection_id,
                    parameters=parameters,
                    executemany=executemany,
                    error=error,
                    rowcount=rowcount,
                    request_id=info.id if info is not None else None,
                    after_call=info is not None and info.call_returned,
                    call_site=site,
                    batch_size=batch_size,
                    dialect=dialect,
                )
            else:  # paused: no row, only the text for the journal
                text = recorder.journal_text(sql, dialect)
        except Exception as exc:  # noqa: BLE001
            if (matcher := ctx.capture.sink_matcher) is not None:
                matcher.failed()
            _context_failed(ctx, exc)
            continue
        # the guard stays inline: a statement with no journal takes no extra call on the per-statement path
        if (journal := capture.journal) is not None and text is not None:
            _offer_to_journal(journal, ctx, recorder, event, dialect, text, info, thread, site)


def _offer_to_journal(
    journal: RuntimeJournal,
    ctx: SharpitContext,
    recorder: SqlTraceRecorder,
    event: SqlEvent,
    dialect: Dialect,
    text: str,
    info: RequestInfo | None,
    thread: str,
    site: str | None,
) -> None:
    try:  # its own guard: a journal failure is never reported as the SQL hook's
        if (taken := journal.active_sources) is not None and "sql" not in taken:
            journal.count_refused("sql")  # no event is built that nobody takes
            return
        effect = recorder.effect(event.sql, dialect)
        record, size, started = _journal_event(ctx, recorder, event, text, info, thread, site, effect)
        # SqlTraceRecorder.isFailedOrSlow; the event carries no flag (D-sqlslow)
        journal.offer_flat(record, size, started, event.error is not None or recorder.slow_held(event.duration_ns))
    except Exception as exc:  # noqa: BLE001
        _context_failed(ctx, exc, "sql journal")


def emit(event: SqlEvent) -> None:
    """Route one statement (a source that does not precompute its targets) and deliver it. Never raises."""
    try:
        if INTERNAL.get():
            return
        deliver(event, recording(event.engine, event.source))
    except Exception as exc:  # noqa: BLE001 - a source never changes the host's query
        routing_failed(exc)


def deliver(event: SqlEvent, targets: list[SharpitContext]) -> None:
    """Send one statement to ``targets``, then to the session sink. Never raises; the caller did the routing."""
    try:
        if targets:
            _record(event, targets)
        sink = _sink
        if sink is not None:
            driver = getattr(getattr(event.engine, "dialect", None), "driver", None)
            if isinstance(driver, str):
                _drivers.add(driver)
            sink.on_sql(event, TEST.get())
    except Exception as exc:  # noqa: BLE001 - a source never changes the host's query
        routing_failed(exc)


def set_session_sink(sink: SessionSink | None) -> None:
    # one sink per process, read lock-free by emit
    global _sink  # noqa: PLW0603
    _sink = sink
    if sink is None:
        _drivers.clear()


def session_sink() -> SessionSink | None:
    return _sink


def runtime_gate() -> RuntimeGate | None:
    """The collector of a test session that asked for the runtime gate; asked at an install, a start and a stop."""
    return getattr(_sink, "runtime_gate", None)


def _refresh() -> None:
    # swapped whole under the lock, read lock-free
    global _refs  # noqa: PLW0603
    _refs = tuple(weakref.ref(c) for c in _contexts.values())


def add_context(ctx: SharpitContext) -> None:
    with _lock:
        _contexts[ctx.context_id] = ctx
        _refresh()


def remove_context(ctx: SharpitContext) -> None:
    with _lock:
        _contexts.pop(ctx.context_id, None)
        _refresh()


def contexts() -> list[SharpitContext]:
    """Every context that receives statements now."""
    return [ctx for ref in _refs if (ctx := ref()) is not None]


def installed(ctx: SharpitContext) -> None:
    """Called once by each ``install()``, whatever is switched on in it."""
    global _installs  # noqa: PLW0603
    with _lock:
        _installations[ctx.context_id] = ctx
        _installs += 1
    if (gate := runtime_gate()) is not None:
        gate.installed(ctx)


def installations() -> list[SharpitContext]:
    """The context of every application in memory that sharpit was installed in."""
    with _lock:
        return list(_installations.values())


def installs() -> int:
    """How often sharpit was installed in this process, also in an application that is gone by now."""
    return _installs


def routes_context(ctx: SharpitContext) -> bool:
    """Whether ``ctx`` is currently receiving SQL statements routed by dispatch."""
    with _lock:
        return ctx.context_id in _contexts


def clear_contexts() -> None:
    with _lock:
        _contexts.clear()
        _installations.clear()
        _refresh()


def engine_drivers() -> set[str]:
    """``engine.dialect.driver`` of every engine an event came from while the sink was set."""
    return set(_drivers)
