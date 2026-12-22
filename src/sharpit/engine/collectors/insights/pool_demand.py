"""What the recorded connections say about each pool's demand (BootUI ``PoolDemand.measure``, v2.8.0).

BootUI measures how long each checkout waited. SQLAlchemy reports no wait, so sharpit never computes one from a zero:
``Measurement.waits`` says what is proven instead.

- ``none``: no checkout of the window waited, because the pool has no queue or never had every slot taken;
- ``timed-out``: at least one checkout waited the pool's whole timeout and got nothing;
- ``unknown``: neither is proven, and ``unknown_because`` says why. A pool that was full may have made callers wait.

Not ported, because each needs the wait of the checkouts that succeeded: the queue-pressure trigger, the wait
percentiles, the peak queue and the first-in first-out replay that sizes a larger pool.

A pool timeout fires no pool event. It is read from the exceptions the capture recorded, so its count is a minimum. The
exception names no pool: it is attributed only when exactly one registered engine can make a caller wait.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple

from sharpit.engine.collectors.insights.requests import Request, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.sqla.leases import PoolFacts

POOL_TIMEOUT = "sqlalchemy.exc.TimeoutError"  # SQLAlchemy raises it for a pool timeout and nothing else

Waits = Literal["none", "timed-out", "unknown"]
Unknown = Literal[
    "unregistered",  # no registered engine has the name any more
    "unknown-pool",  # a pool class whose queueing sharpit does not know
    "not-followed",  # the pool's events were not followed for the whole window
    "was-full",
    "detached",  # a connection left the pool: a full interval may have ended unseen
    "connect-failed",  # as above
    "unattributed-timeout",  # a pool timed out, and it may be this one
]
Span = tuple[int, int]


class Held(NamedTuple):
    """One connection held from ``obtained_ns`` to ``ended_ns`` (the snapshot's instant while it is still open)."""

    obtained_ns: int
    ended_ns: int
    statements: int  # -1: unknown
    request_id: str | None
    request: Request | None
    thread: str | None
    still_open: bool


class Occupancy(NamedTuple):
    peak: int
    p99: int
    mean: float


@dataclass(frozen=True)
class HoldTime:
    """Where the hold time of the connections whose SQL is known went."""

    total_ns: int = 0
    sql_ns: int = 0
    outbound_ns: int = 0
    top_non_sql_route: str | None = None

    @property
    def non_sql_ns(self) -> int:
        return self.total_ns - self.sql_ns


@dataclass(frozen=True)
class Measurement:
    data_source: str
    facts: PoolFacts | None
    waits: Waits
    unknown_because: tuple[Unknown, ...]
    completed: int
    in_flight: int
    timeouts: int  # a minimum: only those that left a handler or were logged
    connect_errors: int
    occupancy: Occupancy
    hold: HoldTime
    most_per_request: int
    nested_on_one_thread: bool | None  # None: unknown, since every task of an event loop shares its thread
    leaked: int

    @property
    def attempts(self) -> int:
        return self.completed + self.in_flight + self.timeouts + self.connect_errors


def measure(snapshot: Snapshot) -> dict[str, Measurement]:
    """Stand-in: what an evaluator that trusts SQLAlchemy's zero waits would answer for every data source."""
    names = {text_or_none(event.get("dataSource")) for event in snapshot.records.get("connection", ())}
    return {
        name: Measurement(name, None, "none", (), 0, 0, 0, 0, Occupancy(0, 0, 0.0), HoldTime(), 0, False, 0)
        for name in names | set(snapshot.pools)
        if name
    }
