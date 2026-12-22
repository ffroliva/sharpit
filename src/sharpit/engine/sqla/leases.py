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

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

MAX_TRACKED = 4096  # SqlTraceRecorder.MAX_TRACKED_OPEN_CHECKOUTS
MARKS_KEY = "sharpit_pool"  # the pool's marks in a record's ``info``: a release names no pool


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
    pool_class: str
    queues: bool | None  # a caller can wait for a slot; None: a pool class sharpit does not know
    maximum: int | None
    timeout_ms: int | None
    is_async: bool
    local: bool  # the database runs on this machine
    active: int | None
    since_ns: int  # its events were followed from here on, without a gap
    full_ns: int
    detached_ns: int
    failed_ns: int


def open_connections(ctx: SharpitContext) -> OpenConnections:
    """Not followed yet: nothing is reported open."""
    del ctx
    return OpenConnections()


def _is_local(url: Any) -> bool:
    return url is None


def pool_facts(ctx: SharpitContext) -> dict[str, PoolFacts]:
    """Not followed yet: every pool is reported without a mark."""
    registry = ctx.capture.engine_registry
    names = [] if registry is None else [name for name, _ in registry.engines()]
    return {name: PoolFacts(name, "", True, 0, 0, False, False, 0, time.perf_counter_ns(), 0, 0, 0) for name in names}
