"""Connections held now, and what is known of each pool (BootUI ``OpenConnectionLease``, ``PoolFacts``).

SQLAlchemy reports no wait for a connection: nothing fires when a caller starts to wait, nor when it gives up. A caller
waits only while every slot is taken, but neither a pool seen full nor one not seen full proves anything about waits.
``PoolMarks`` keeps the most slots seen taken at once, whoever took them (sharpit's own reads too).

A queue pool opens a connection only when none is idle, so the connections it has open tell how many it had out at once.
The number is a lower bound: it is read at pool events, so a connection that is still being opened counts only when
another event fires meanwhile, and overflow connections closed before the first event are gone. The counters read here
take no lock.

A detach and a failed connect give a slot back without a ``checkin``, so what the pool reached before can go unseen:
both are marked, and leave the waits of that pool unknown.

A pool dies with its engine, and ``Engine.dispose()`` replaces it. One at which a caller may have waited stays in
``_gone``, and one that leaked a connection in ``_leaks``: numbers and names, so no pool, engine or connection is kept
alive. The report says when others are left out. Several pools can have had one name, so each has a number of its own.
"""

from __future__ import annotations

import itertools
import math
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from sharpit.engine import sqla as _sqla
from sharpit.engine.sqla.inspect import maximum_pool_size

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.sqla.connections import Checkout
    from sharpit.engine.sqla.inspect import EngineRegistry

MAX_TRACKED = 4096  # SqlTraceRecorder.MAX_TRACKED_OPEN_CHECKOUTS
MAX_GONE = 64  # pools that are gone and may have made a caller wait
MAX_LEAKS = 1024  # pools that are gone and leaked: apart, so that they push out no pool at which a caller waited
MARKS_KEY = "sharpit_pool"  # the pool's marks in a record's ``info``: a release names no pool

# why a wait is not ruled out, in the words of the report
FULL = "a pool was full at least once"
CONNECT_FAILED = "a connect failed"
DETACHED = "a connection was detached from its pool"
SEEN_LATE = "a pool was not observed from its first connections"
UNSEEN = "pool events went unobserved for a time"
CLASS_UNKNOWN = "the class of a pool is not known"
RECORD_LOST = "the record of a pool that no longer exists was given up"
SUSPENDED = "the capture was suspended"
UNREADABLE = "the pools could not be read"

# reentrant: the garbage collector can run a pool event on a thread that already holds it
_lock = threading.RLock()
_open: dict[Checkout, None] = {}
_untracked = 0  # leases opened past the cap and not released yet
_marks: dict[int, PoolMarks] = {}  # by the pool's id, until ``_collected`` takes it out
_gone: deque[PoolMarks] = deque()
_leaks: deque[PoolMarks] = deque()
_leaks_lost = False  # one of ``_leaks`` was given up
_numbers = itertools.count(1)
_left_out = False  # a pool is gone without a record: nothing pointed at a wait there, or its record was given up
_lost = False  # a record was given up
_following = False  # the pool listeners are on


class PoolMarks:
    """One pool's limits, and the most connections it was seen to have out at once."""

    __slots__ = ("leaked", "maximum", "most", "names", "number", "pool", "queues", "timeout_ms", "unproven")

    def __init__(self, pool: Any) -> None:
        key = id(pool)
        collected = _collected  # held here: the module's names are None when a pool is freed as the process ends
        self.pool = weakref.ref(pool, lambda _: collected(key, self))
        self.number = next(_numbers)  # never used again, as an ``id`` is
        self.names: dict[str, str] = {}  # the data source it is, by the id of the context that registered its engine
        self.maximum = maximum_pool_size(pool)
        self.queues = _queues(pool)
        self.timeout_ms = _timeout_ms(pool) if self.maximum is not None else None
        self.most = self.leaked = 0
        # a queue pool keeps the first ``size()`` connections it opens, so one that has opened fewer was never full:
        # following it from now on misses nothing. Connects that failed before now are the one thing this cannot see
        followed = _following and self.maximum is not None and pool.overflow() < 0
        self.unproven: str | None = None if followed else SEEN_LATE  # why, when what the pool reached can be unseen

    def sample(self) -> None:
        """Counters only: nothing borrows a connection, and the lock its callers share is not taken."""
        if self.maximum is None or (pool := self.pool()) is None:
            return
        opened = pool.size() + pool.overflow()
        if opened > self.most:
            with _lock:
                self.most = max(self.most, opened)

    def name_for(self, ctx: SharpitContext) -> str | None:
        """The pool's data source name for ``ctx``. Kept, so that the pool still has it once it is gone."""
        name = self.names.get(ctx.context_id)
        registry = ctx.capture.engine_registry
        if name is None and registry is not None and (name := registry.name_of_pool(self.pool())) is not None:
            self.names[ctx.context_id] = name
        return name

    @property
    def doubts(self) -> tuple[str, ...]:
        """Why a caller may have waited here. None: the pool has no queue, or no event saw it full."""
        if not self.queues:
            return ()
        if self.maximum is None:
            found = [CLASS_UNKNOWN]
        else:
            found = [FULL] if self.most >= self.maximum else []
            found += [self.unproven] if self.unproven else []
        return tuple(found)


class Lease(NamedTuple):
    """One connection an application holds."""

    data_source: str | None
    epoch_ms: int
    obtained_ns: int
    request_id: str | None
    pool: int | None = None  # ``PoolFacts.number``


class Leak(NamedTuple):
    """The connections of one pool that were collected without close."""

    data_source: str
    pool: int | None  # ``PoolFacts.number``
    connections: int


@dataclass(frozen=True)
class OpenConnections:
    """The leases open at ``at_ns``. ``overflowed``: more than ``MAX_TRACKED`` were open, so the list is incomplete."""

    leases: tuple[Lease, ...] = ()
    at_ns: int = -1
    overflowed: bool = False
    leaked: dict[str, int] = field(default_factory=dict[str, int])  # collected without close, by data source
    leaks: tuple[Leak, ...] = ()  # the same by pool, with the pools no engine uses any more
    leaks_lost: bool = False  # more than ``MAX_LEAKS`` pools that are gone leaked: the oldest are not in ``leaks``


@dataclass(frozen=True)
class PoolFacts:
    """What is known of one pool. ``data_source`` is the registry's display name, which holds the host, port and
    database of the engine's URL, never its user, password or query; None: no registered engine's."""

    data_source: str | None
    maximum: int | None  # None: it has no limit, or sharpit does not know its class (``may_have_waited``)
    timeout_ms: int | None  # None: a caller waits for ever, or never
    most: int  # connections seen out at once: a lower bound
    doubts: tuple[str, ...] = ()  # why a caller may have waited here
    current: bool = True  # a registered engine uses it now
    local: bool = False  # the database runs on this machine
    number: int | None = None  # tells the pool from an earlier one of the same name

    @property
    def may_have_waited(self) -> bool:
        return bool(self.doubts)


@dataclass(frozen=True)
class Pools:
    known: tuple[PoolFacts, ...] = ()
    left_out: bool = False  # pools that are gone are missing from ``known``
    gaps: tuple[str, ...] = (UNREADABLE,)  # why a pool at which a caller waited can be missing, or was not followed


def marks_of(pool: Any) -> PoolMarks:
    marks = _marks.get(id(pool))
    return marks if marks is not None else _marks.setdefault(id(pool), PoolMarks(pool))


def observe(pool: Any) -> None:
    """Create a pool's marks once the listeners are on, before its first checkout changes ``overflow()``."""
    if _following:
        marks_of(pool)


def _collected(key: int, marks: PoolMarks) -> None:
    """The pool is gone. One without a doubt or a leak leaves no record."""
    global _left_out, _lost, _leaks_lost  # noqa: PLW0603
    try:
        if _marks.get(key) is not marks:
            return
        if marks.leaked:
            _leaks.append(marks)
            if len(_leaks) > MAX_LEAKS:
                _leaks_lost = True
                _leaks.popleft()
        if marks.doubts:
            _gone.append(marks)  # before it leaves ``_marks``: a reader finds it in one of the two
            if len(_gone) > MAX_GONE:
                _left_out = _lost = True  # before the loss, for the same reason
                _gone.popleft()
        else:
            _left_out = True
        del _marks[key]
    except Exception:  # noqa: BLE001, S110 - runs in the host's garbage collection and while the process ends
        pass


def follow() -> None:
    """The pool listeners were just attached: what happened before is unknown."""
    global _following  # noqa: PLW0603
    _following = True
    _missed()


def forget() -> None:
    """The pool listeners are gone, so releases go unseen: no lease can be called open any more."""
    global _following, _untracked  # noqa: PLW0603
    _following = False
    with _lock:
        _open.clear()
        _untracked = 0
    _missed()


def _missed() -> None:
    for marks in list(_marks.values()):  # NOSONAR - snapshot: another thread can add or drop a pool meanwhile
        marks.unproven = UNSEEN


def of_connection(connection_id: int) -> Checkout | None:
    """The open lease of a DBAPI connection that is still alive; the newest one, since an ``id`` is used again."""
    return next((state for state in reversed(list(_open)) if state.connection_id == connection_id), None)


def track(state: Checkout, proxy: Any) -> None:
    global _untracked  # noqa: PLW0603
    state.proxy = weakref.ref(proxy)  # weak: a leaked connection is still collected
    if len(_open) < MAX_TRACKED:
        _open[state] = None
        return
    state.tracked = False
    with _lock:
        _untracked += 1


def release(state: Checkout, marks: PoolMarks | None) -> None:
    """The lease ended. Its proxy is already collected when the application never closed it."""
    global _untracked  # noqa: PLW0603
    if state.tracked:
        _open.pop(state, None)
    else:
        with _lock:
            _untracked = max(0, _untracked - 1)
    if marks is not None and state.proxy is not None and state.proxy() is None:
        with _lock:
            marks.leaked += 1


def _still_open(state: Checkout) -> bool:
    proxy = None if state.proxy is None else state.proxy()
    return proxy is not None and proxy.is_valid


def _data_sources(ctx: SharpitContext, registry: EngineRegistry) -> dict[str, tuple[PoolMarks, Any]]:
    """The marks and one engine of each registered pool, by the name its connections are journaled under:
    ``execution_options()`` returns a second engine over the same pool."""
    found: dict[str, tuple[PoolMarks, Any]] = {}
    for name, engine in registry.engines():
        marks = marks_of(engine.pool)
        found.setdefault(marks.name_for(ctx) or name, (marks, engine))
    return found


def open_connections(ctx: SharpitContext) -> OpenConnections:
    """``SqlTraceRecorder.openConnectionsSnapshot`` for the leases ``ctx`` follows."""
    registry = ctx.capture.engine_registry
    at_ns = time.perf_counter_ns()
    if registry is None:
        return OpenConnections(at_ns=at_ns)
    leases: list[Lease] = []
    for state in list(_open):  # NOSONAR - snapshot: the loop and other threads change the open leases meanwhile
        if not _still_open(state):  # released while no listener saw it
            _open.pop(state, None)
        elif any(ref() is ctx for ref in state.contexts):
            marks = state.marks
            leases.append(
                Lease(marks.name_for(ctx), state.epoch_ms, state.obtained_ns, state.request_id, marks.number)
            )  # fmt: skip
    leaked = {name: marks.leaked for name, (marks, _) in _data_sources(ctx, registry).items() if marks.leaked}
    live = list(_marks.values())  # before the gone ones: a pool that dies in between is in both
    leaks = tuple(
        Leak(name, marks.number, marks.leaked)
        for marks in dict.fromkeys([*live, *_leaks])
        if marks.leaked and (name := marks.name_for(ctx)) is not None
    )
    return OpenConnections(tuple(leases), at_ns, _untracked > 0, leaked, leaks, _leaks_lost)


def _queues(pool: Any) -> bool:
    """Whether a caller can wait for a slot, as far as sharpit knows the pool's class."""
    kinds = _sqla.sqlalchemy_module().pool  # type: ignore[union-attr]  # there is a pool
    if isinstance(pool, kinds.QueuePool):  # AsyncAdaptedQueuePool is a subclass
        return maximum_pool_size(pool) is not None  # an unbounded overflow never makes a caller wait
    return not isinstance(pool, (kinds.NullPool, kinds.StaticPool, kinds.SingletonThreadPool, kinds.AssertionPool))


def _timeout_ms(pool: Any) -> int | None:
    """``pool_timeout`` may be ``None`` or infinite: the pool then never gives up."""
    seconds = pool.timeout()
    return round(seconds * 1000) if seconds is not None and math.isfinite(seconds) else None


_FILE_DATABASES = frozenset({"duckdb", "sqlite"})
_LOCAL_HOSTS = frozenset({"localhost", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", "0.0.0.0"})  # noqa: S104 - compared


def _is_local(url: Any) -> bool:
    """``ComparabilityFacts.isCoLocatedUrl``: a file, memory or socket database, a loopback host, or the machine a
    container runs on. A server's URL without a host is not: the driver takes the host from elsewhere (an ODBC string,
    an environment variable)."""
    host = str(url.query.get("host") or url.host or "").strip("[]").lower()  # psycopg lets the query's host win
    if not host:
        return url.get_backend_name() in _FILE_DATABASES or "unix_socket" in url.query
    return (
        host in _LOCAL_HOSTS
        or host.startswith(("127.", "/"))
        or host == "host.docker.internal"
        or host.endswith(".containers.internal")
    )


def pool_facts(ctx: SharpitContext) -> Pools:
    """Every pool that fired an event or that an engine registered for ``ctx`` has, and those that are gone.

    shortcut: a pool of an unregistered engine that fired no event since the listeners were attached is not seen; no
    public API lists the pools of a process. The finding says so."""
    registry = ctx.capture.engine_registry
    if _sqla.sqlalchemy_module() is None or registry is None:
        return Pools()
    current = {id(marks): (name, engine) for name, (marks, engine) in _data_sources(ctx, registry).items()}
    live = list(_marks.values())  # before the gone ones: a pool that dies in between is in both
    seen = dict.fromkeys([*live, *_gone])
    left_out, lost = _left_out, _lost  # after ``_gone``: a record that is missing there has already set them
    known: list[PoolFacts] = []
    for marks in seen:
        marks.sample()
        name, engine = current.get(id(marks), (marks.name_for(ctx), None))
        local = engine is not None and _is_local(engine.url)
        facts = (marks.maximum, marks.timeout_ms, marks.most, marks.doubts)
        known.append(PoolFacts(name, *facts, current=engine is not None, local=local, number=marks.number))
    gaps = [RECORD_LOST] if lost else []
    if ctx.capture.connections_interrupted:
        gaps.append(SUSPENDED)
    return Pools(tuple(known), left_out, tuple(gaps))
