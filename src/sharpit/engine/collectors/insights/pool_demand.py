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

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, NamedTuple

from sharpit.engine.collectors.insights.requests import Request, count, project_requests, text_or_none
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


@dataclass
class Demand:
    """One data source's evidence and what it measures."""

    data_source: str
    held: list[Held] = field(default_factory=list[Held])
    timeouts: list[tuple[str | None, Request | None]] = field(default_factory=list[tuple[str | None, Request | None]])
    connect_errors: int = 0


@dataclass(frozen=True)
class Analysis:
    demands: tuple[tuple[Demand, Measurement], ...]
    unplaced: int  # connection events without a data source name or a checkout time
    unattributed_timeouts: int


def _sweep(spans: Sequence[Span]) -> Occupancy:
    """``sweepIntervals``: how many spans were open at once. At one instant a release comes before a checkout."""
    if not spans:
        return Occupancy(0, 0, 0.0)
    edges = sorted(edge for start, end in spans if end > start for edge in ((start, 1), (end, -1)))
    if not edges:
        return Occupancy(1, 1, 0.0)
    at_level: dict[int, int] = defaultdict(int)
    open_now = peak = area = 0
    previous = edges[0][0]
    for at, step in edges:
        at_level[open_now] += at - previous
        area += open_now * (at - previous)
        previous = at
        open_now += step
        peak = max(peak, open_now)
    total = max(end for _, end in spans) - min(start for start, _ in spans)
    return Occupancy(peak, _level_at(at_level, total * 0.99), area / total)


def _level_at(at_level: dict[int, int], target: float) -> int:
    cumulative = 0
    for level in sorted(at_level):
        cumulative += at_level[level]
        if cumulative >= target:
            return level
    return max(at_level)


class _Merged:
    """``mergeSpans`` and ``overlapMerged``: disjoint spans in order, and how much of an interval they cover."""

    def __init__(self, spans: Iterable[Span]) -> None:
        self.spans: list[Span] = []
        for start, end in sorted(spans):
            if self.spans and start <= self.spans[-1][1]:
                self.spans[-1] = (self.spans[-1][0], max(self.spans[-1][1], end))
            else:
                self.spans.append((start, end))
        self.ends = [end for _, end in self.spans]

    def overlap(self, start: int, end: int) -> int:
        total = 0
        for i in range(bisect_right(self.ends, start), len(self.spans)):
            if self.spans[i][0] >= end:
                break
            total += min(end, self.spans[i][1]) - max(start, self.spans[i][0])
        return total


def _child_spans(request: Request, *sources: str) -> _Merged:
    """The spans of the work done under ``request``, on the clock of ``checkoutNanos``."""
    spans: list[Span] = []
    for source in sources:
        for event in request.children.get(source, []):
            ended, took = count(event.get("completedNanos")), count(event.get("durationNanos"))
            if ended is None or took is None or took <= 0:
                continue
            if source != "sql" or event.get("provenance") == "EXECUTION":
                spans.append((ended - took, ended))
    return _Merged(spans)


def _by_request(held: Iterable[Held]) -> dict[str, list[Held]]:
    grouped: dict[str, list[Held]] = defaultdict(list)
    for lease in held:
        if lease.request_id is not None and lease.ended_ns > lease.obtained_ns:
            grouped[lease.request_id].append(lease)
    return grouped


def _most_at_once(held: Sequence[Held]) -> int:
    """``_sweep``'s peak alone: this runs for every request."""
    open_now = peak = 0
    for _, step in sorted(edge for lease in held for edge in ((lease.obtained_ns, 1), (lease.ended_ns, -1))):
        open_now += step
        peak = max(peak, open_now)
    return peak


def _hold_time(completed: list[Held]) -> HoldTime:
    """``decomposeHoldTime``. A request that held two connections at once is left out: its SQL cannot be placed on
    either. So is a connection whose statements left no timed span."""
    total = sql_total = outbound_total = 0
    non_sql_by_route: dict[str, int] = defaultdict(int)
    for leases in _by_request(completed).values():
        request = leases[0].request
        if request is None or _most_at_once(leases) > 1:
            continue
        sql, outbound = _child_spans(request, "sql"), _child_spans(request, "rest-client", "ai")
        for lease in leases:
            held = lease.ended_ns - lease.obtained_ns
            in_sql = sql.overlap(lease.obtained_ns, lease.ended_ns)
            if in_sql == 0 and lease.statements != 0:
                continue
            total += held
            sql_total += in_sql
            outbound_total += min(held - in_sql, outbound.overlap(lease.obtained_ns, lease.ended_ns))
            non_sql_by_route[request.route] += held - in_sql
    top = min(non_sql_by_route, key=lambda route: (-non_sql_by_route[route], route), default=None)
    return HoldTime(total, sql_total, outbound_total, top if top and non_sql_by_route[top] else None)


def _nested_on_one_thread(completed: list[Held], facts: PoolFacts | None) -> bool | None:
    """``hasSameThreadNestedOverlap``, for engines whose thread runs one unit of work at a time."""
    if facts is None or facts.is_async:
        return None
    for leases in _by_request(completed).values():
        by_thread: dict[str, list[Held]] = defaultdict(list)
        for lease in leases:
            if lease.thread:
                by_thread[lease.thread].append(lease)
        if any(_most_at_once(same_thread) > 1 for same_thread in by_thread.values()):
            return True
    return False


def _why_unknown(facts: PoolFacts | None, held: list[Held], unattributed: int) -> tuple[Unknown, ...]:
    """Every reason a wait cannot be ruled out since the first recorded checkout; empty when none is left."""
    if facts is None:
        return ("unregistered",)
    if facts.queues is None:
        return ("unknown-pool",)
    if not facts.queues:
        return ()
    start = min((lease.obtained_ns for lease in held), default=None)
    checks: tuple[tuple[Unknown, bool], ...] = (
        ("not-followed", start is None or facts.since_ns > start),
        ("was-full", start is not None and facts.full_ns >= start),
        ("detached", start is not None and facts.detached_ns >= start),
        ("connect-failed", start is not None and facts.failed_ns >= start),
        ("unattributed-timeout", unattributed > 0),
    )
    return tuple(reason for reason, applies in checks if applies)


def _measured(snapshot: Snapshot, demand: Demand, unattributed: int) -> Measurement:
    facts = snapshot.pools.get(demand.data_source)
    completed = [lease for lease in demand.held if not lease.still_open]
    unknown = () if demand.timeouts else _why_unknown(facts, demand.held, unattributed)
    return Measurement(
        data_source=demand.data_source,
        facts=facts,
        waits="timed-out" if demand.timeouts else "unknown" if unknown else "none",
        unknown_because=unknown,
        completed=len(completed),
        in_flight=len(demand.held) - len(completed),
        timeouts=len(demand.timeouts),
        connect_errors=demand.connect_errors,
        occupancy=_sweep([(lease.obtained_ns, lease.ended_ns) for lease in demand.held]),
        hold=_hold_time(completed) if snapshot.available("sql") else HoldTime(),
        most_per_request=max((_most_at_once(leases) for leases in _by_request(demand.held).values()), default=1),
        nested_on_one_thread=_nested_on_one_thread(completed, facts),
        leaked=snapshot.open_connections.leaked.get(demand.data_source, 0),
    )


def _only_queueing_pool(snapshot: Snapshot) -> str | None:
    """The one registered pool a timeout can come from, else ``None``."""
    able = [facts for facts in snapshot.pools.values() if facts.queues is not False]
    return able[0].data_source if len(able) == 1 and able[0].queues else None


class _Collector:
    """``collectEvents``: each data source's connections, failed connects and timeouts."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.demands: dict[str, Demand] = {}
        self.unplaced = self.unattributed = 0

    @cached_property
    def requests(self) -> dict[str, Request]:
        """Each request with its work, joined only once a connection or a timeout needs it."""
        return {r.request_id: r for r in project_requests(self.snapshot, "sql", "rest-client", "ai")}

    def _demand(self, data_source: str) -> Demand:
        return self.demands.setdefault(data_source, Demand(data_source))

    def _owner(self, event: dict[str, object]) -> tuple[str | None, Request | None]:
        owner = self.snapshot.request_index.owner(event)
        if owner is None:
            return text_or_none(event.get("requestId")), None
        return owner.request_id, self.requests.get(owner.request_id)

    def connection(self, event: dict[str, object]) -> None:
        name = text_or_none(event.get("dataSource"))
        if name is not None and event.get("failed"):
            self._demand(name).connect_errors += 1
            return
        obtained, took = count(event.get("checkoutNanos")), count(event.get("durationNanos"))
        if name is None or obtained is None or took is None or obtained < 0 or took < 0:
            self.unplaced += 1
            return
        request_id, request = self._owner(event)
        statements, thread = count(event.get("statements")), text_or_none(event.get("thread"))
        self._demand(name).held.append(
            Held(
                obtained, obtained + took, -1 if statements is None else statements, request_id, request, thread, False
            )
        )

    def open_leases(self) -> None:
        """A lease that ended after the leases were read and before the journal was is already among the events."""
        opened = self.snapshot.open_connections
        ended = {(name, held.obtained_ns) for name, demand in self.demands.items() for held in demand.held}
        for lease in opened.leases:
            if lease.data_source is None or opened.at_ns < lease.obtained_ns:
                continue
            if (lease.data_source, lease.obtained_ns) not in ended:
                request = self.requests.get(lease.request_id or "")
                self._demand(lease.data_source).held.append(
                    Held(lease.obtained_ns, opened.at_ns, -1, lease.request_id, request, None, still_open=True)
                )

    def timeouts(self) -> None:
        target = _only_queueing_pool(self.snapshot)
        for event in self.snapshot.records.get("exception", ()):
            if event.get("exceptionClass") != POOL_TIMEOUT:
                continue
            if target is None:
                self.unattributed += 1
            else:
                self._demand(target).timeouts.append(self._owner(event))


def analyse(snapshot: Snapshot) -> Analysis:
    collector = _Collector(snapshot)
    for event in snapshot.records.get("connection", ()):
        collector.connection(event)
    collector.open_leases()
    collector.timeouts()
    return Analysis(
        tuple((d, _measured(snapshot, d, collector.unattributed)) for d in collector.demands.values()),
        collector.unplaced,
        collector.unattributed,
    )


def measure(snapshot: Snapshot) -> dict[str, Measurement]:
    """``PoolDemand.measure``: each data source's measurement, by name."""
    return {demand.data_source: measurement for demand, measurement in analyse(snapshot).demands}
