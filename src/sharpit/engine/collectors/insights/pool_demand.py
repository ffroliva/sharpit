"""What the recorded connections say about each data source (BootUI ``PoolDemand.measure``, v2.8.0).

BootUI measures how long each checkout waited. SQLAlchemy reports no wait, so sharpit never computes one from a zero:
``Measurement.doubts`` says why a wait of the recorded window is not ruled out. Without a doubt the evidence is still
only what was recorded: a wait while connection attempts were failing leaves no trace.

Not ported, because each needs the wait of the checkouts that succeeded: the queue-pressure trigger, the wait
percentiles, the peak queue and the first-in first-out replay that sizes a larger pool.

A pool timeout fires no pool event. It is read from the exceptions the capture recorded, so its count is a minimum. The
exception names no pool, and nothing else tells which one it was, so a timeout belongs to no data source here.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import NamedTuple, cast

from sharpit.engine.collectors.insights.requests import Request, count, most_at_once, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.sqla.leases import SUSPENDED, PoolFacts

POOL_TIMEOUT = "sqlalchemy.exc.TimeoutError"  # SQLAlchemy raises it for a pool timeout and nothing else

ANYIO_WORKER = "AnyIO worker thread"  # the name AnyIO gives them; Starlette runs a sync endpoint on one

Span = tuple[int, int]
Owner = tuple[str | None, Request | None]  # the request id of an event, and its request when that was recorded


class Held(NamedTuple):
    """One connection held from ``obtained_ns`` to ``ended_ns`` (the snapshot's instant while it is still open)."""

    obtained_ns: int
    ended_ns: int
    statements: int  # -1: unknown
    request_id: str | None
    request: Request | None
    still_open: bool
    reserved: bool = False  # kept by the journal only because it was held long: left out of the checkouts and medians
    on_worker: bool = False  # taken on a worker thread of AnyIO, as by a sync route; False too when not known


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
    pools: tuple[PoolFacts, ...]  # every known pool that had the name; ``hold`` and the counts are of all of them
    doubts: tuple[str, ...]  # why a caller may have waited; empty: nothing recorded points at a wait
    completed: int
    in_flight: int
    connect_errors: int
    hold: HoldTime
    most_per_request: int
    nested_on_workers: bool  # each request that held two or more at once took them all on worker threads of AnyIO
    leaked: int


@dataclass
class Demand:
    """The recorded connections of one data source."""

    data_source: str
    held: list[Held] = field(default_factory=list[Held])
    connect_errors: int = 0


@dataclass(frozen=True)
class Analysis:
    demands: tuple[tuple[Demand, Measurement], ...]
    timeouts: tuple[Owner, ...]
    reserved_timeouts: int  # those of them the journal kept only because they failed
    touched: frozenset[str]  # the requests with a connection, a failed connect or a timeout
    unplaced: int  # connection events without a data source name or a checkout time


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


def _window_doubts(snapshot: Snapshot, timeouts: tuple[Owner, ...]) -> list[str]:
    """Why every data source is undecided: a missing event can be a timeout, or a pool that was full."""
    found = {
        "a checkout timed out, and SQLAlchemy does not report at which pool": timeouts,
        "exceptions are not available": not snapshot.available("exception"),
        "the recording was cleared": snapshot.cleared_events,
        SUSPENDED: snapshot.http_suspended,
        "an event was dropped": snapshot.status.get("droppedEvents"),
    }
    return [*snapshot.pools.gaps, *(reason for reason, holds in found.items() if holds)]


def _measured(
    snapshot: Snapshot, demand: Demand, elsewhere: Mapping[str, list[Span]], window_doubts: list[str]
) -> Measurement:
    pools = tuple(facts for facts in snapshot.pools.known if facts.data_source == demand.data_source)
    doubts = [doubt for facts in pools for doubt in facts.doubts] if pools else ["its pool is not known"]
    completed = [lease for lease in demand.held if not lease.still_open]
    at_once = [(most_at_once(_spans(leases)), leases) for leases in _by_request(demand.held).values()]
    return Measurement(
        data_source=demand.data_source,
        pools=pools,
        doubts=tuple(dict.fromkeys([*doubts, *window_doubts])),
        completed=len(completed),
        in_flight=len(demand.held) - len(completed),
        connect_errors=demand.connect_errors,
        hold=_hold_time(completed, elsewhere) if snapshot.available("sql") else HoldTime(),
        most_per_request=max((most for most, _ in at_once), default=1),
        nested_on_workers=all(lease.on_worker for most, leases in at_once if most >= 2 for lease in leases),
        leaked=snapshot.open_connections.leaked.get(demand.data_source, 0),
    )


def _elsewhere(demands: Iterable[Demand], data_source: str) -> dict[str, list[Span]]:
    """What each request held of the other data sources."""
    held: dict[str, list[Span]] = defaultdict(list)
    for demand in demands:
        if demand.data_source != data_source:
            for request_id, leases in _by_request(demand.held).items():
                held[request_id] += _spans(leases)
    return held


class _Collector:
    """``collectEvents``: each data source's connections and failed connects, and the timeouts."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.demands: dict[str, Demand] = {}
        self.touched: set[str] = set()
        self.unplaced = 0
        self.reserved_timeouts = 0

    @cached_property
    def requests(self) -> dict[str, Request]:
        """Each request with its work, joined only once a connection or a timeout needs it."""
        return {r.request_id: r for r in project_requests(self.snapshot, "sql", "ai")}

    def _demand(self, data_source: str) -> Demand:
        return self.demands.setdefault(data_source, Demand(data_source))

    def _owner(self, event: dict[str, object]) -> Owner:
        owner = self.snapshot.request_index.owner(event)
        if owner is None:
            return text_or_none(event.get("requestId")), None
        request = self.requests.get(owner.request_id)
        if request is not None:
            self.touched.add(request.request_id)
        return owner.request_id, request

    def connection(self, event: dict[str, object], reserved: bool) -> None:
        name = text_or_none(event.get("dataSource"))
        if name is not None and event.get("failed"):
            self._demand(name).connect_errors += 1
            self._owner(event)  # its request is counted, as BootUI's
            return
        obtained, took = count(event.get("checkoutNanos")), count(event.get("durationNanos"))
        if name is None or obtained is None or took is None or obtained < 0 or took < 0:
            self.unplaced += 1
            return
        request_id, request = self._owner(event)
        statements = count(event.get("statements"))
        self._demand(name).held.append(
            Held(
                obtained,
                obtained + took,
                -1 if statements is None else statements,
                request_id,
                request,
                False,
                reserved,
                event.get("thread") == ANYIO_WORKER,
            )  # fmt: skip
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

    def timeouts(self) -> Iterator[Owner]:
        """The timeouts, then the errors the application raised from one. The same timeout can be logged and then
        wrapped, so a wrapper counts only in a request without a timeout yet: the count stays a minimum."""
        wrappers: list[tuple[int, dict[str, object]]] = []
        reserved = self.snapshot.reserved.get("exception", 0)
        counted: set[str | None] = set()
        for position, event in enumerate(self.snapshot.records.get("exception", ())):
            types = event.get("types")
            if event.get("exceptionClass") == POOL_TIMEOUT:
                owner = self._owner(event)
                counted.add(owner[0])
                self.reserved_timeouts += position < reserved
                yield owner
            elif isinstance(types, list) and POOL_TIMEOUT in cast("list[object]", types):
                wrappers.append((position, event))
        for position, event in wrappers:
            owner = self._owner(event)
            if owner[0] not in counted:
                counted.add(owner[0])
                self.reserved_timeouts += position < reserved
                yield owner


def analyse(snapshot: Snapshot) -> Analysis:
    collector = _Collector(snapshot)
    reserved = snapshot.reserved.get("connection", 0)
    for position, event in enumerate(snapshot.records.get("connection", ())):
        collector.connection(event, position < reserved)
    collector.open_leases()
    demands, timeouts = collector.demands.values(), tuple(collector.timeouts())
    window_doubts = _window_doubts(snapshot, timeouts)
    return Analysis(
        tuple((d, _measured(snapshot, d, _elsewhere(demands, d.data_source), window_doubts)) for d in demands),
        timeouts,
        collector.reserved_timeouts,
        frozenset(collector.touched),
        collector.unplaced,
    )


def measure(snapshot: Snapshot) -> dict[str, Measurement]:
    """``PoolDemand.measure``: each data source's measurement, by name. Its consumer is the pool sizing report (BootUI
    ``get_database_connection_pool_sizing``), which is not ported yet."""
    return {demand.data_source: measurement for demand, measurement in analyse(snapshot).demands}
