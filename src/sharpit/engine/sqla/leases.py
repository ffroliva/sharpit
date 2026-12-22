"""Connections held now, and what the pool events prove about each pool (BootUI ``OpenConnectionLease``, ``PoolFacts``).

SQLAlchemy reports no wait for a connection: nothing fires when a caller starts to wait, nor when it gives up. What its
public events do show is when a pool had every slot taken. A caller waits only then, so a pool that was never full made
nobody wait. A full pool proves nothing: somebody may have waited, or not. ``PoolMarks`` keeps the last time of each
fact that decides it, for the process, whoever took the connection (sharpit's own reads take slots too).

``checkedout()`` still counts the slot during ``checkin``, so sampling there and at ``checkout`` sees every full
interval that ends in a release. One that ends in a ``detach`` or in a failed connect fires no such sample: both are
marked, and make the answer unknown.
"""

from __future__ import annotations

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

    __slots__ = ("detached_ns", "failed_ns", "full_ns", "leaked", "maximum", "pool", "since_ns")

    def __init__(self, pool: Any) -> None:
        self.pool = weakref.ref(pool)
        self.maximum = maximum_pool_size(pool)
        self.full_ns = self.detached_ns = self.failed_ns = self.leaked = 0
        self.since_ns = time.perf_counter_ns()

    def sample(self) -> None:
        """Mark the pool full when every slot is taken now. Counters only: nothing borrows a connection."""
        if self.maximum is not None and (pool := self.pool()) is not None and pool.checkedout() >= self.maximum:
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
    """One registered engine's pool: its limits, and its marks. Never a URL, a host or a user."""

    data_source: str
    queues: bool | None  # a caller can wait for a slot; None: a pool class sharpit does not know
    maximum: int | None
    timeout_ms: int | None
    local: bool  # the database runs on this machine
    since_ns: int  # its events were followed from here on, without a gap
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
    leaked = {name: marks.leaked for name, engine in registry.engines() if (marks := _marks.get(engine.pool))}
    return OpenConnections(tuple(leases), at_ns, _untracked > 0, {name: n for name, n in leaked.items() if n})


def _queues(sa: Any, pool: Any) -> bool | None:
    if isinstance(pool, sa.pool.QueuePool):  # AsyncAdaptedQueuePool is a subclass
        return maximum_pool_size(pool) is not None  # an unbounded overflow never makes a caller wait
    unqueued = (sa.pool.NullPool, sa.pool.StaticPool, sa.pool.SingletonThreadPool, sa.pool.AssertionPool)
    return False if isinstance(pool, unqueued) else None


_LOCAL_HOSTS = frozenset({"localhost", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", "0.0.0.0"})  # noqa: S104 - compared


def _is_local(url: Any) -> bool:
    """``ComparabilityFacts.isCoLocatedUrl``: a file, memory or socket database, a loopback host, or the machine a
    container runs on."""
    host = str(url.host or url.query.get("host") or "").strip("[]").lower()
    return (
        not host
        or host in _LOCAL_HOSTS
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
    full_now = maximum is not None and pool.checkedout() >= maximum
    full_ns = now if full_now else 0 if marks is None else marks.full_ns
    return PoolFacts(
        data_source=name,
        queues=queues,
        maximum=maximum,
        timeout_ms=round(pool.timeout() * 1000) if queues else None,
        local=_is_local(engine.url),
        since_ns=now if marks is None else max(marks.since_ns, _followed_since.get(ctx, now)),
        full_ns=full_ns,
        full_ms=(time.time_ns() - now + full_ns) // 1_000_000 if full_ns else None,
        detached_ns=0 if marks is None else marks.detached_ns,
        failed_ns=0 if marks is None else marks.failed_ns,
    )


def pool_facts(ctx: SharpitContext) -> Pools:
    """The pools of the engines registered for ``ctx``."""
    sa, registry = _sqla.sqlalchemy_module(), ctx.capture.engine_registry
    if sa is None or registry is None:
        return Pools()
    return Pools({name: _facts(sa, ctx, name, engine) for name, engine in registry.engines()})
