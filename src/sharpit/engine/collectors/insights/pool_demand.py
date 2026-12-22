"""What the recorded connections say about each pool's demand (BootUI ``PoolDemand.measure``, v2.8.0).

BootUI measures how long each checkout waited. SQLAlchemy reports no wait, so sharpit never computes one from a zero:
``Measurement.waits`` says what is proven instead.

- ``none``: no checkout of the window waited, because the pool has no queue or never had every slot taken;
- ``timed-out``: at least one checkout waited the pool's whole timeout and got nothing;
- ``unknown``: neither is proven, and ``unknown_because`` says why. A pool that was full may have made callers wait.

Not ported, because each needs the wait of the checkouts that succeeded: the queue-pressure trigger, the wait
percentiles, the peak queue and the first-in first-out replay that sizes a larger pool.

A pool timeout fires no pool event. It is read from the exceptions the capture recorded, so its count is a minimum. The
exception names no pool. ``_attributed`` names one only when every other pool is excluded by evidence; otherwise the
timeout is reported without an owner (``Unowned``), with the pools that cannot be excluded.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, NamedTuple, cast

from sharpit.engine.collectors.insights.requests import Request, count, most_at_once, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.sqla.leases import PoolFacts, Pools, Reason

POOL_TIMEOUT = "sqlalchemy.exc.TimeoutError"  # SQLAlchemy raises it for a pool timeout and nothing else
# a handler releases what it holds before the timeout is recorded. If that takes longer, the timeout loses its owner
RECORDED_WITHIN_MS = 1_000

Waits = Literal["none", "timed-out", "unknown"]
# "unregistered": no pool of that name is known. "unattributed-timeout": a pool timed out, and it may be this one.
# "forgotten": more pools are gone than are remembered, and one of them may have had the name
Unknown = Reason | Literal["unregistered", "unattributed-timeout", "forgotten"]
Span = tuple[int, int]


class Held(NamedTuple):
    """One connection held from ``obtained_ns`` to ``ended_ns`` (the snapshot's instant while it is still open)."""

    obtained_ns: int
    ended_ns: int
    statements: int  # -1: unknown
    request_id: str | None
    request: Request | None
    still_open: bool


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
    hold: HoldTime
    most_per_request: int
    leaked: int


@dataclass
class Demand:
    """One data source's evidence and what it measures."""

    data_source: str
    held: list[Held] = field(default_factory=list[Held])
    timeouts: list[tuple[str | None, Request | None]] = field(default_factory=list[tuple[str | None, Request | None]])
    connect_errors: int = 0


@dataclass(frozen=True)
class Suspects:
    """The pools that cannot be excluded as the one that timed out."""

    names: frozenset[str] = frozenset()  # registered engines' pools, present or past
    unregistered: bool = False  # a pool of an engine that is not registered
    unseen: bool = False  # the pools that were observed do not account for the timeout

    def __or__(self, other: Suspects) -> Suspects:
        return Suspects(
            self.names | other.names, self.unregistered or other.unregistered, self.unseen or other.unseen
        )  # fmt: skip


@dataclass
class Unowned:
    """The timeouts whose pool is not proven, and the suspects of all of them."""

    timeouts: list[tuple[str | None, Request | None]]
    suspects: Suspects


@dataclass(frozen=True)
class Analysis:
    demands: tuple[tuple[Demand, Measurement], ...]
    unplaced: int  # connection events without a data source name or a checkout time
    unowned: Unowned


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


def _child_spans(request: Request, source: str) -> list[Span]:
    """The spans of the work done under ``request``, on the clock of ``checkoutNanos``."""
    spans: list[Span] = []
    for event in request.children.get(source, []):
        ended, took = count(event.get("completedNanos")), count(event.get("durationNanos"))
        if ended is None or took is None or took <= 0:
            continue
        if source != "sql" or event.get("provenance") == "EXECUTION":
            spans.append((ended - took, ended))
    return spans


def _by_request(held: Iterable[Held]) -> dict[str, list[Held]]:
    grouped: dict[str, list[Held]] = defaultdict(list)
    for lease in held:
        if lease.request_id is not None and lease.ended_ns > lease.obtained_ns:
            grouped[lease.request_id].append(lease)
    return grouped


def _spans(held: Iterable[Held]) -> Iterable[Span]:
    return ((lease.obtained_ns, lease.ended_ns) for lease in held)


def _own_sql(lease: Held, sql: list[Span], others: _Merged) -> _Merged | None:
    """The SQL that ran on ``lease``; None when some could have run on ``others``, the connections of other data sources
    that the request held meanwhile. A SQL event names no data source, but the lease counts its statements: when as many
    ran while it was held alone, the rest are not its."""
    if not others.overlap(lease.obtained_ns, lease.ended_ns):
        return _Merged(sql)
    own = [s for s in sql if s[1] > lease.obtained_ns and s[0] < lease.ended_ns and not others.overlap(*s)]
    return _Merged(own) if len(own) == lease.statements else None


def _hold_time(completed: list[Held], elsewhere: Mapping[str, list[Span]]) -> HoldTime:
    """``decomposeHoldTime``. A request that held two connections at once is left out: its SQL cannot be placed on
    either. So is a connection whose statements left no timed span, or cannot be told from another data source's.
    ``elsewhere``: what each request held of the other data sources."""
    total = sql_total = outbound_total = 0
    non_sql_by_route: dict[str, int] = defaultdict(int)
    for request_id, leases in _by_request(completed).items():
        request = leases[0].request
        if request is None or most_at_once(_spans(leases)) > 1:
            continue
        sql, outbound = _child_spans(request, "sql"), _Merged(_child_spans(request, "ai"))
        others = _Merged(elsewhere.get(request_id, ()))
        for lease in leases:
            if (own := _own_sql(lease, sql, others)) is None:
                continue
            held = lease.ended_ns - lease.obtained_ns
            in_sql = own.overlap(lease.obtained_ns, lease.ended_ns)
            if in_sql == 0 and lease.statements != 0:
                continue
            total += held
            sql_total += in_sql
            outbound_total += min(held - in_sql, outbound.overlap(lease.obtained_ns, lease.ended_ns))
            non_sql_by_route[request.route] += held - in_sql
    top = min(non_sql_by_route, key=lambda route: (-non_sql_by_route[route], route), default=None)
    return HoldTime(total, sql_total, outbound_total, top if top and non_sql_by_route[top] else None)


def _why_unknown(pools: Pools, demand: Demand, suspects: Suspects) -> tuple[Unknown, ...]:
    """Every reason a wait cannot be ruled out for the recorded checkouts, at any pool that had the name; empty when
    none is left. The first of them may have begun to wait one pool timeout before it got its connection; without a
    timeout, at any time."""
    generations = [facts for facts in pools if facts.data_source == demand.data_source]
    if not generations:
        return ("unregistered",)
    if not demand.held:
        return ("not-followed",)
    first = min(lease.obtained_ns for lease in demand.held)
    found: dict[Unknown, None] = {}
    for facts in generations:
        start = 0 if facts.timeout_ms is None else first - facts.timeout_ms * 1_000_000
        if facts.doubt is not None:
            found |= {reason: None for reason, last_ns in facts.doubt.reasons.items() if last_ns >= start}
        if pools.forgotten_ns and pools.forgotten_ns >= start:
            found["forgotten"] = None
    if demand.data_source in suspects.names:
        found["unattributed-timeout"] = None
    return tuple(found)


def _measured(
    snapshot: Snapshot, demand: Demand, suspects: Suspects, elsewhere: Mapping[str, list[Span]]
) -> Measurement:
    facts = snapshot.pools.named.get(demand.data_source)
    completed = [lease for lease in demand.held if not lease.still_open]
    unknown = () if demand.timeouts else _why_unknown(snapshot.pools, demand, suspects)
    return Measurement(
        data_source=demand.data_source,
        facts=facts,
        waits="timed-out" if demand.timeouts else "unknown" if unknown else "none",
        unknown_because=unknown,
        completed=len(completed),
        in_flight=len(demand.held) - len(completed),
        timeouts=len(demand.timeouts),
        connect_errors=demand.connect_errors,
        hold=_hold_time(completed, elsewhere) if snapshot.available("sql") else HoldTime(),
        most_per_request=max((most_at_once(_spans(leases)) for leases in _by_request(demand.held).values()), default=1),
        leaked=snapshot.open_connections.leaked.get(demand.data_source, 0),
    )


def _excluded(facts: PoolFacts, at_ms: int) -> bool:
    """The pool provably did not raise a timeout recorded at ``at_ms``: it always had a free connection until then, it
    never times out, or it was gone. A caller that waits, and then its exception, keep the pool alive.

    That it was not full lately is no proof: an exception can be recorded long after it was raised."""
    doubt = facts.doubt
    if doubt is None or doubt.after_ms > at_ms:
        return True
    if facts.timeout_ms is None and "unknown-pool" not in doubt.reasons:
        return True
    return facts.gone_ms is not None and facts.gone_ms < at_ms - RECORDED_WITHIN_MS


def _fits(facts: PoolFacts, at_ms: int) -> bool:
    """The pool can have been full while the caller waited. If not, a pool that was not observed may have timed out."""
    if facts.doubt is None or facts.timeout_ms is None:
        return False
    return facts.doubt.until_ms >= at_ms - RECORDED_WITHIN_MS - facts.timeout_ms


def _attributed(pools: Pools, at_ms: int) -> str | Suspects:
    """The data source of the pool that raised a timeout recorded at ``at_ms``, when every other pool is excluded."""
    left = [facts for facts in pools if not _excluded(facts, at_ms)]
    names = frozenset(facts.data_source for facts in left if facts.data_source is not None)
    unregistered = any(facts.data_source is None for facts in left)
    unseen = (
        at_ms < pools.followed_ms
        or (pools.forgotten_ms > 0 and pools.forgotten_ms >= at_ms - RECORDED_WITHIN_MS)
        or not any(_fits(facts, at_ms) for facts in left)
    )
    if len(names) == 1 and not unregistered and not unseen:
        return next(iter(names))
    return Suspects(names, unregistered, unseen)


def _elsewhere(demands: Iterable[Demand], data_source: str) -> dict[str, list[Span]]:
    """What each request held of the other data sources."""
    held: dict[str, list[Span]] = defaultdict(list)
    for demand in demands:
        if demand.data_source != data_source:
            for request_id, leases in _by_request(demand.held).items():
                held[request_id] += _spans(leases)
    return held


class _Collector:
    """``collectEvents``: each data source's connections, failed connects and timeouts."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.demands: dict[str, Demand] = {}
        self.unplaced = 0
        self.unowned = Unowned([], Suspects())

    @cached_property
    def requests(self) -> dict[str, Request]:
        """Each request with its work, joined only once a connection or a timeout needs it."""
        return {r.request_id: r for r in project_requests(self.snapshot, "sql", "ai")}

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
        statements = count(event.get("statements"))
        self._demand(name).held.append(
            Held(obtained, obtained + took, -1 if statements is None else statements, request_id, request, False)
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
                    Held(lease.obtained_ns, opened.at_ns, -1, lease.request_id, request, still_open=True)
                )

    def _pool_timeouts(self) -> Iterator[tuple[dict[str, object], tuple[str | None, Request | None]]]:
        """The timeouts, then the errors the application raised from one. The same timeout can be logged and then
        wrapped, so a wrapper counts only in a request without a timeout yet: the count stays a minimum."""
        wrappers: list[dict[str, object]] = []
        counted: set[str | None] = set()
        for event in self.snapshot.records.get("exception", ()):
            types = event.get("types")
            if event.get("exceptionClass") == POOL_TIMEOUT:
                owner = self._owner(event)
                counted.add(owner[0])
                yield event, owner
            elif isinstance(types, list) and POOL_TIMEOUT in cast("list[object]", types):
                wrappers.append(event)
        for event in wrappers:
            owner = self._owner(event)
            if owner[0] not in counted:
                counted.add(owner[0])
                yield event, owner

    def timeouts(self) -> None:
        for event, owner in self._pool_timeouts():
            found = _attributed(self.snapshot.pools, count(event.get("epochMillis")) or 0)
            if isinstance(found, Suspects):
                self.unowned.timeouts.append(owner)
                self.unowned.suspects |= found
            else:
                self._demand(found).timeouts.append(owner)


def analyse(snapshot: Snapshot) -> Analysis:
    collector = _Collector(snapshot)
    for event in snapshot.records.get("connection", ()):
        collector.connection(event)
    collector.open_leases()
    collector.timeouts()
    demands, suspects = collector.demands.values(), collector.unowned.suspects
    return Analysis(
        tuple((d, _measured(snapshot, d, suspects, _elsewhere(demands, d.data_source))) for d in demands),
        collector.unplaced,
        collector.unowned,
    )


def measure(snapshot: Snapshot) -> dict[str, Measurement]:
    """``PoolDemand.measure``: each data source's measurement, by name. Its consumer is the pool sizing report (BootUI
    ``get_database_connection_pool_sizing``), which is not ported yet."""
    return {demand.data_source: measurement for demand, measurement in analyse(snapshot).demands}
