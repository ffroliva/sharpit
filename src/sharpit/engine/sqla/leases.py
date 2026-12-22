"""Connections held now, and what the pool events prove about each pool (BootUI ``OpenConnectionLease``, ``PoolFacts``).

SQLAlchemy reports no wait for a connection: nothing fires when a caller starts to wait, nor when it gives up. What its
public events do show is when a pool had every slot taken. A caller waits only then, so a pool that was never full made
nobody wait. A full pool proves nothing: somebody may have waited, or not. ``PoolMarks`` keeps the times that decide it,
for the process, whoever took the connection (sharpit's own reads take slots too).

``checkedout()`` still counts the slot during ``checkin``, so sampling there and at ``checkout`` sees every full
interval that ends in a release. One that ends in a ``detach`` or in a failed connect fires no such sample: both are
marked, and make the answer unknown.

``checkedout()`` takes the lock that every caller of the pool shares, so it is asked only once the pool has opened every
connection it may open; before that no caller can wait.

A pool dies with its engine, and ``Engine.dispose()`` replaces it. When a caller may have waited at it, its marks stay
in ``_gone``: numbers and names, so no pool, engine or connection is kept alive. Past ``MAX_GONE`` only the time until
when a lost one may have counted stays (``Pools.forgotten_ns``), which makes an answer unknown, never clean.
"""

from __future__ import annotations

import math
import threading
import time
import weakref
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from sharpit.engine import sqla as _sqla
from sharpit.engine.sqla.inspect import maximum_pool_size

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.sqla.connections import Checkout
    from sharpit.engine.sqla.inspect import EngineRegistry

MAX_TRACKED = 4096  # SqlTraceRecorder.MAX_TRACKED_OPEN_CHECKOUTS
MAX_GONE = 64  # pools that are gone and may have made a caller wait
MARKS_KEY = "sharpit_pool"  # the pool's marks in a record's ``info``: a release names no pool

# reentrant: the garbage collector can run a pool event on a thread that already holds it
_lock = threading.RLock()
_open: dict[Checkout, None] = {}
_untracked = 0  # leases opened past the cap and not released yet
_marks: dict[int, PoolMarks] = {}  # by the pool's id, until ``_collected`` takes it out
_gone: deque[PoolMarks] = deque()
_forgotten = (0, 0)  # when the last record fell out of ``_gone``: ``perf_counter_ns``, and epoch milliseconds
_following = False  # the pool listeners are on
_followed_ms = 0  # since when, epoch milliseconds

Reason = Literal[
    "unknown-pool",  # a pool class whose queueing sharpit does not know
    "not-followed",  # the pool's events were not followed from its first connection
    "was-full",
    "detached",  # a connection left the pool: a full interval may have ended unseen
    "connect-failed",  # as above
]


@dataclass(frozen=True)
class Doubt:
    """A caller may have waited at the pool. A pool without one had a free connection all the time, or no queue."""

    after_ms: int  # epoch milliseconds: up to here it had a free connection; 0: that is not known
    until_ms: int  # epoch milliseconds: the last reason
    reasons: Mapping[Reason, int]  # the last time of each, on the clock of ``checkoutNanos``


class PoolMarks:
    """One pool's limits and monotonic marks (``perf_counter_ns``, the clock of ``checkoutNanos``); 0 means never."""

    __slots__ = (
        "detached_ns", "failed_ns", "free_ms", "full_ns", "gone_ms", "known", "leaked", "max_overflow", "maximum",
        "names", "pool", "queues", "since_ns", "timeout_ms",
    )  # fmt: skip

    def __init__(self, pool: Any) -> None:
        key = id(pool)
        self.pool = weakref.ref(pool, lambda _: _collected(key, self))
        self.names: dict[str, str] = {}  # the data source it is, by the id of the context that registered its engine
        self.maximum = maximum_pool_size(pool)
        self.max_overflow = 0 if self.maximum is None else self.maximum - pool.size()
        self.known, self.queues = _queueing(pool)
        self.timeout_ms = _timeout_ms(pool) if self.queues else None
        self.full_ns = self.detached_ns = self.failed_ns = self.leaked = 0
        # epoch milliseconds: the last time it had a free connection before it was first full. An exception is dated
        # with that clock. The slot of a connection still being opened is taken before any event says so, hence not the
        # time of the first full mark
        self.free_ms = _epoch_ms()
        self.gone_ms: int | None = None
        # a queue pool keeps the first ``size()`` connections it opens, so one that has opened fewer was never full:
        # following it from now on misses nothing. Connects that failed before now are the one thing this cannot see
        from_start = _following and self.maximum is not None and pool.overflow() < 0
        self.since_ns = 0 if from_start else time.perf_counter_ns()

    def sample(self) -> None:
        """Mark the pool full when every slot is taken now. Counters only: nothing borrows a connection."""
        if self.maximum is None or (pool := self.pool()) is None:
            return
        now_ms = 0 if self.full_ns else _epoch_ms()  # before the counters: the pool can fill right after them
        if pool.overflow() >= self.max_overflow and pool.checkedout() >= self.maximum:
            self.full_ns = time.perf_counter_ns()
        elif not self.full_ns:
            self.free_ms = now_ms

    def name_for(self, ctx: SharpitContext) -> str | None:
        """The pool's data source name for ``ctx``. Kept, so that the pool still has it once it is gone."""
        name = self.names.get(ctx.context_id)
        registry = ctx.capture.engine_registry
        if name is None and registry is not None and (name := registry.name_of_pool(self.pool())) is not None:
            self.names[ctx.context_id] = name
        return name

    def doubt(self) -> Doubt | None:
        now = time.perf_counter_ns()
        if not self.known:
            return Doubt(0, _epoch_ms(), {"unknown-pool": now})
        found: dict[Reason, int] = {
            "not-followed": self.since_ns,
            "was-full": self.full_ns,
            "detached": self.detached_ns,
            "connect-failed": self.failed_ns,
        }
        reasons: dict[Reason, int] = {reason: at for reason, at in found.items() if at}
        if not self.queues or not reasons:
            return None
        after_ms = self.free_ms if reasons.keys() == {"was-full"} else 0
        return Doubt(after_ms, _epoch_ms() - (now - max(reasons.values())) // 1_000_000, reasons)


class Lease(NamedTuple):
    """One connection an application holds."""

    data_source: str | None
    epoch_ms: int
    obtained_ns: int
    request_id: str | None


@dataclass(frozen=True)
class OpenConnections:
    """The leases open at ``at_ns``. ``overflowed``: more than ``MAX_TRACKED`` were open, so the list is incomplete."""

    leases: tuple[Lease, ...] = ()
    at_ns: int = -1
    overflowed: bool = False
    leaked: dict[str, int] = field(default_factory=dict[str, int])  # collected without close, by data source


@dataclass(frozen=True)
class PoolFacts:
    """One pool's limits, and what its marks leave open. ``data_source`` is the registry's display name, which holds the
    host, port and database of the engine's URL, never its user, password or query; None: no registered engine's."""

    data_source: str | None
    maximum: int | None
    timeout_ms: int | None  # None: a caller waits for ever, or never
    doubt: Doubt | None
    local: bool = False  # the database runs on this machine
    gone_ms: int | None = None  # epoch milliseconds: when the pool was collected


@dataclass(frozen=True)
class Pools:
    """Every pool the process is known to have had since ``followed_ms``."""

    named: Mapping[str, PoolFacts] = field(default_factory=dict[str, PoolFacts])  # the registered engines' pools now
    others: tuple[PoolFacts, ...] = ()  # those an engine had before, those that are gone, those of other engines
    followed_ms: int = 0
    # until when a pool counted whose record is lost: ``perf_counter_ns``, and epoch milliseconds
    forgotten_ns: int = 0
    forgotten_ms: int = 0

    def __iter__(self) -> Iterator[PoolFacts]:
        yield from self.named.values()
        yield from self.others


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


def marks_of(pool: Any) -> PoolMarks:
    marks = _marks.get(id(pool))
    return marks if marks is not None else _marks.setdefault(id(pool), PoolMarks(pool))


def _collected(key: int, marks: PoolMarks) -> None:
    """The pool is gone. One that provably made nobody wait leaves nothing behind."""
    global _forgotten  # noqa: PLW0603
    try:
        if _marks.get(key) is not marks:
            return
        marks.gone_ms = _epoch_ms()
        if marks.doubt() is not None:
            _gone.append(marks)  # before it leaves ``_marks``: a reader finds it in one of the two
            if len(_gone) > MAX_GONE:
                _forgotten = (time.perf_counter_ns(), _epoch_ms())  # before the loss, for the same reason
                _gone.popleft()
        del _marks[key]
    except Exception:  # noqa: BLE001, S110 - runs in the host's garbage collection, also while the process ends
        pass


def note_failed_connect(pool: Any) -> None:
    """A failed connect gives its slot back without a ``checkin``."""
    marks_of(pool).failed_ns = time.perf_counter_ns()


def note_detached(marks: PoolMarks) -> None:
    """A ``detach`` fires after the slot was given back."""
    marks.detached_ns = time.perf_counter_ns()


def follow() -> None:
    """The pool listeners were just attached: what happened before is unknown."""
    global _following, _followed_ms  # noqa: PLW0603
    _following, _followed_ms = True, _epoch_ms()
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
    for marks in list(_marks.values()):
        marks.since_ns = time.perf_counter_ns()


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
    for state in list(_open):
        if not _still_open(state):  # released while no listener saw it
            _open.pop(state, None)
        elif any(ref() is ctx for ref in state.contexts):
            leases.append(Lease(state.marks.name_for(ctx), state.epoch_ms, state.obtained_ns, state.request_id))
    leaked = {name: marks.leaked for name, (marks, _) in _data_sources(ctx, registry).items()}
    return OpenConnections(tuple(leases), at_ns, _untracked > 0, {name: n for name, n in leaked.items() if n})


def _queueing(pool: Any) -> tuple[bool, bool]:
    """Whether sharpit knows how the pool's class queues, and whether a caller can wait for a slot."""
    kinds = _sqla.sqlalchemy_module().pool  # type: ignore[union-attr]  # there is a pool
    if isinstance(pool, kinds.QueuePool):  # AsyncAdaptedQueuePool is a subclass
        return True, maximum_pool_size(pool) is not None  # an unbounded overflow never makes a caller wait
    unqueued = (kinds.NullPool, kinds.StaticPool, kinds.SingletonThreadPool, kinds.AssertionPool)
    return isinstance(pool, unqueued), False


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
    current = _data_sources(ctx, registry)
    now = {id(marks) for marks, _ in current.values()}
    live = list(_marks.values())  # before the gone ones: a pool that dies in between is in both
    seen, forgotten = [*live, *_gone], _forgotten
    for marks in live:
        marks.sample()

    def facts(name: str | None, marks: PoolMarks, *, local: bool = False) -> PoolFacts:
        return PoolFacts(name, marks.maximum, marks.timeout_ms, marks.doubt(), local, marks.gone_ms)

    return Pools(
        {name: facts(name, marks, local=_is_local(engine.url)) for name, (marks, engine) in current.items()},
        tuple(facts(marks.name_for(ctx), marks) for marks in dict.fromkeys(seen) if id(marks) not in now),
        _followed_ms,
        *forgotten,
    )
