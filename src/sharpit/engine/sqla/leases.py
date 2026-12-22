"""Connections held now, and what the pool events prove about each pool (BootUI ``OpenConnectionLease``, ``PoolFacts``).

SQLAlchemy reports no wait for a connection: nothing fires when a caller starts to wait, nor when it gives up. What its
public events do show is when a pool had every slot taken. A caller waits only then, so a pool that was never full made
nobody wait. A full pool proves nothing: somebody may have waited, or not. ``PoolMarks`` keeps the last time of each
fact that decides it, for the process, whoever took the connection (sharpit's own reads take slots too).

``checkedout()`` still counts the slot during ``checkin``, so sampling there and at ``checkout`` sees every full
interval that ends in a release. One that ends in a ``detach`` or in a failed connect fires no such sample: both are
marked, and make the answer unknown.

``checkedout()`` takes the lock that every caller of the pool shares, so it is asked only once the pool has opened every
connection it may open; before that no caller can wait.
"""

from __future__ import annotations

import math
import threading
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from sharpit.engine import sqla as _sqla
from sharpit.engine.sqla.inspect import maximum_pool_size

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.sqla.connections import Checkout
    from sharpit.engine.sqla.inspect import EngineRegistry

MAX_TRACKED = 4096  # SqlTraceRecorder.MAX_TRACKED_OPEN_CHECKOUTS
MARKS_KEY = "sharpit_pool"  # the pool's marks in a record's ``info``: a release names no pool

# reentrant: the garbage collector can run a pool event on a thread that already holds it
_lock = threading.RLock()
_open: dict[Checkout, None] = {}
_untracked = 0  # leases opened past the cap and not released yet
_marks: weakref.WeakKeyDictionary[Any, PoolMarks] = weakref.WeakKeyDictionary()
_followed_since: weakref.WeakKeyDictionary[SharpitContext, int] = weakref.WeakKeyDictionary()


class PoolMarks:
    """One pool's monotonic marks (``perf_counter_ns``, the clock of ``checkoutNanos``); 0 means never."""

    __slots__ = (
        "detached_ns", "failed_ns", "from_start", "full_ns", "leaked", "max_overflow", "maximum", "pool", "since_ns",
    )  # fmt: skip

    def __init__(self, pool: Any) -> None:
        self.pool = weakref.ref(pool)
        self.maximum = maximum_pool_size(pool)
        self.max_overflow = 0 if self.maximum is None else self.maximum - pool.size()
        # a queue pool keeps the first ``size()`` connections it opens, so one that has opened fewer was never full:
        # following it from now on misses nothing. Connects that failed before now are the one thing this cannot see
        self.from_start = self.maximum is not None and pool.overflow() < 0
        self.full_ns = self.detached_ns = self.failed_ns = self.leaked = 0
        self.since_ns = time.perf_counter_ns()

    def sample(self) -> None:
        """Mark the pool full when every slot is taken now. Counters only: nothing borrows a connection."""
        if (
            self.maximum is not None
            and (pool := self.pool()) is not None
            and pool.overflow() >= self.max_overflow
            and pool.checkedout() >= self.maximum
        ):
            self.full_ns = time.perf_counter_ns()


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
    """One registered engine's pool: its limits, and its marks. ``data_source`` is the registry's display name, which
    holds the host, port and database of the engine's URL, never its user, password or query."""

    data_source: str
    queues: bool | None  # a caller can wait for a slot; None: a pool class sharpit does not know
    maximum: int | None
    timeout_ms: int | None  # None: a caller waits for ever, or never
    local: bool  # the database runs on this machine
    since_ns: int  # its events were followed from here on, without a gap; 0: from its first connection
    full_ns: int
    full_ms: int | None  # ``full_ns`` on the wall clock, which an exception is dated with; None: never full
    detached_ns: int
    failed_ns: int


@dataclass(frozen=True)
class Pools:
    """The facts of the registered engines' pools, by data source name."""

    named: Mapping[str, PoolFacts] = field(default_factory=dict[str, PoolFacts])
    # until when a pool of no registered engine can have timed out a caller; None: none was seen full
    unnamed_until_ms: int | None = None


def marks_of(pool: Any) -> PoolMarks:
    marks = _marks.get(pool)
    return marks if marks is not None else _marks.setdefault(pool, PoolMarks(pool))


def note_failed_connect(pool: Any) -> None:
    """A failed connect gives its slot back without a ``checkin``."""
    marks_of(pool).failed_ns = time.perf_counter_ns()


def note_detached(marks: PoolMarks) -> None:
    """A ``detach`` fires after the slot was given back."""
    marks.detached_ns = time.perf_counter_ns()


def follow(ctx: SharpitContext) -> None:
    """``ctx`` takes pool events from now on: what happened before it did is unknown to it."""
    _followed_since[ctx] = time.perf_counter_ns()


def forget() -> None:
    """The pool listeners are gone, so releases go unseen: no lease can be called open any more."""
    global _untracked  # noqa: PLW0603
    with _lock:
        _open.clear()
        _untracked = 0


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


def _data_sources(registry: EngineRegistry) -> dict[str, Any]:
    """One engine of each registered pool, by the name its connections are journaled under: ``execution_options()``
    returns a second engine over the same pool."""
    return {registry.name_of_pool(engine.pool) or name: engine for name, engine in registry.engines()}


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
            leases.append(Lease(registry.name_of_pool(state.pool), state.epoch_ms, state.obtained_ns, state.request_id))
    leaked = {
        name: marks.leaked for name, engine in _data_sources(registry).items() if (marks := _marks.get(engine.pool))
    }
    return OpenConnections(tuple(leases), at_ns, _untracked > 0, {name: n for name, n in leaked.items() if n})


def _queues(sa: Any, pool: Any) -> bool | None:
    if isinstance(pool, sa.pool.QueuePool):  # AsyncAdaptedQueuePool is a subclass
        return maximum_pool_size(pool) is not None  # an unbounded overflow never makes a caller wait
    unqueued = (sa.pool.NullPool, sa.pool.StaticPool, sa.pool.SingletonThreadPool, sa.pool.AssertionPool)
    return False if isinstance(pool, unqueued) else None


def _timeout_ms(pool: Any) -> int | None:
    """``pool_timeout`` may be ``None`` or infinite: the pool then never gives up."""
    seconds = pool.timeout()
    return round(seconds * 1000) if seconds is not None and math.isfinite(seconds) else None


def _full_ns(pool: Any, marks: PoolMarks | None, now: int) -> int:
    maximum = maximum_pool_size(pool)
    if maximum is not None and pool.checkedout() >= maximum:
        return now
    return 0 if marks is None else marks.full_ns


def _wall_ms(at_ns: int, now: int) -> int:
    return (time.time_ns() - now + at_ns) // 1_000_000


def _unnamed_until_ms(sa: Any, registry: EngineRegistry) -> int | None:
    """``Pools.unnamed_until_ms``. A ``detach`` or a failed connect can end a full interval without a full mark."""
    now, moments = time.perf_counter_ns(), list[int]()
    for pool, marks in [(pool, _marks.get(pool)) for ref in _marks.keyrefs() if (pool := ref()) is not None]:
        queues = _queues(sa, pool)
        if marks is None or queues is False or registry.name_of_pool(pool) is not None:
            continue
        if queues is None:
            moments.append(_wall_ms(now, now))
        elif (timeout_ms := _timeout_ms(pool)) is not None:
            last = max(_full_ns(pool, marks, now), marks.detached_ns, marks.failed_ns)
            moments += [_wall_ms(last, now) + timeout_ms] if last else []
    return max(moments, default=None)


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


def _facts(sa: Any, ctx: SharpitContext, name: str, engine: Any) -> PoolFacts:
    pool = engine.pool
    marks = _marks.get(pool)
    queues = _queues(sa, pool)
    maximum = maximum_pool_size(pool)
    now = time.perf_counter_ns()
    full_ns = _full_ns(pool, marks, now)
    followed = _followed_since.get(ctx, now)
    if marks is None:
        since_ns = now
    else:
        since_ns = 0 if marks.from_start and marks.since_ns >= followed else max(marks.since_ns, followed)
    return PoolFacts(
        data_source=name,
        queues=queues,
        maximum=maximum,
        timeout_ms=_timeout_ms(pool) if queues else None,
        local=_is_local(engine.url),
        since_ns=since_ns,
        full_ns=full_ns,
        full_ms=_wall_ms(full_ns, now) if full_ns else None,
        detached_ns=0 if marks is None else marks.detached_ns,
        failed_ns=0 if marks is None else marks.failed_ns,
    )


def pool_facts(ctx: SharpitContext) -> Pools:
    """The pools of the engines registered for ``ctx``, and until when another one can have timed out.

    shortcut: a pool that no event named since the listeners were attached is not seen; upgrade if a timeout of such a
    pool is ever blamed on a registered one that was full at the same time."""
    sa, registry = _sqla.sqlalchemy_module(), ctx.capture.engine_registry
    if sa is None or registry is None:
        return Pools()
    named = {name: _facts(sa, ctx, name, engine) for name, engine in _data_sources(registry).items()}
    return Pools(named, _unnamed_until_ms(sa, registry))
