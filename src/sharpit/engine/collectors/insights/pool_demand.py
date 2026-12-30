"""What the recorded connections say about each data source (BootUI ``PoolDemand.measure``, v2.8.0).

BootUI measures how long each checkout waited. SQLAlchemy reports no wait, so sharpit never computes one from a zero:
``Measurement.doubts`` says why a wait of the recorded window is not ruled out. Without a doubt the evidence is still
only what was recorded: a wait while connection attempts were failing leaves no trace.

Not ported, because each needs the wait of the checkouts that succeeded: the queue-pressure trigger, the wait
percentiles, the peak queue and the first-in first-out replay that sizes a larger pool.

A pool timeout fires no pool event. It is read from the exceptions the capture recorded, so its count is a minimum. The
exception names no pool, and nothing else tells which one it was, so a timeout belongs to no data source here.

A data source can have had several pools, one after the other. ``pool-demand`` describes data sources; the sizing report
judges a pool, so it asks ``analyse`` to keep them apart.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from itertools import accumulate
from typing import NamedTuple, cast

from sharpit.engine.collectors.insights.requests import Request, count, most_at_once, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.sqla.leases import SUSPENDED, UNSEEN, PoolFacts

POOL_TIMEOUT = "sqlalchemy.exc.TimeoutError"  # SQLAlchemy raises it for a pool timeout and nothing else

CLEARED = "the recording was cleared"
DROPPED = "an event was dropped"
GAPS = frozenset({CLEARED, DROPPED, SUSPENDED, UNSEEN})  # connections can have been in use without a record

Span = tuple[int, int]
Source = tuple[str, int | None]  # a data source name, and one pool of it or None for all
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
    pools: tuple[PoolFacts, ...]  # the known pools that ``hold`` and the counts are of
    doubts: tuple[str, ...]  # why a caller may have waited; empty: nothing recorded points at a wait
    completed: int  # without those the journal kept only because they were held long
    in_flight: int
    connect_errors: int
    hold: HoldTime
    most_per_request: int
    leaked: int  # by the pools in use now


@dataclass
class Demand:
    """The recorded connections of one data source, or of one of its pools."""

    data_source: str
    pool: int | None = None  # ``PoolFacts.number``; None: of every pool that had the name
    held: list[Held] = field(default_factory=list[Held])
    connect_errors: int = 0

    @property
    def source(self) -> Source:
        return self.data_source, self.pool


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


def _held_twice(spans: Iterable[Span]) -> Iterator[Span]:
    """Where at least two of ``spans`` overlap."""
    open_now = since = 0
    for at, step in sorted(edge for start, end in spans for edge in ((start, 1), (end, -1))):
        if open_now > 1 and at > since:
            yield since, at
        open_now, since = open_now + step, at


class _Work:
    """What one request held and ran, put in order once however many connections it held."""

    def __init__(self, request: Request | None) -> None:
        self.request = request
        self.held: dict[Source, _Merged] = {}

    def _ran(self, source: str) -> list[Span]:
        return _child_spans(self.request, source) if self.request else []

    @cached_property
    def sql(self) -> list[Span]:
        return sorted(self._ran("sql"), key=lambda span: span[1])

    @cached_property
    def merged_sql(self) -> _Merged:
        return _Merged(self.sql)

    @cached_property
    def outbound(self) -> _Merged:
        return _Merged([*self._ran("rest-client"), *self._ran("ai")])

    @cached_property
    def any_source(self) -> _Merged:
        return _Merged(span for held in self.held.values() for span in held.spans)

    @cached_property
    def several_sources(self) -> _Merged:
        return _Merged(_held_twice(span for held in self.held.values() for span in held.spans))

    @cached_property
    def sql_ends(self) -> list[int]:
        return [end for _, end in self.sql]

    @cached_property
    def sql_starts(self) -> list[int]:
        """The earliest start of each statement and those that ended after it."""
        return list(accumulate((start for start, _ in reversed(self.sql)), min))[::-1]

    def _alone(self, source: Source, span: Span) -> bool:
        """No other data source's connection was held during ``span``."""
        return not self.several_sources.overlap(*span) and (
            self.any_source.overlap(*span) == self.held[source].overlap(*span)
        )

    def _sql_during(self, start: int, end: int) -> Iterator[Span]:
        for i in range(bisect_right(self.sql_ends, start), len(self.sql)):
            if self.sql_starts[i] >= end:
                return
            if self.sql[i][0] < end:
                yield self.sql[i]

    def in_sql(self, source: Source, lease: Held) -> int | None:
        """How long SQL ran on ``lease``; None when some could have run on the connections of other data sources that
        the request held meanwhile. A SQL event names no data source, but the lease counts its statements: when as many
        ran while it was held alone, the rest are not its."""
        held = (lease.obtained_ns, lease.ended_ns)
        if not self.several_sources.overlap(*held):
            return self.merged_sql.overlap(*held)
        own = [span for span in self._sql_during(*held) if self._alone(source, span)]
        return _Merged(own).overlap(*held) if len(own) == lease.statements else None


def _hold_time(source: Source, completed: list[Held], works: dict[str, _Work]) -> HoldTime:
    """``decomposeHoldTime``. A request that held two connections at once is left out: its SQL cannot be placed on
    either. So is a connection whose statements left no timed span, or cannot be told from another data source's.
    ``works``: by request id, with what the request held of every data source."""
    total = sql_total = outbound_total = 0
    non_sql_by_route: dict[str, int] = defaultdict(int)
    for request_id, leases in _by_request(completed).items():
        request = leases[0].request
        if request is None or most_at_once(_spans(leases)) > 1:
            continue
        work = works[request_id]
        for lease in leases:
            if (in_sql := work.in_sql(source, lease)) is None:
                continue
            held = lease.ended_ns - lease.obtained_ns
            if in_sql == 0 and lease.statements != 0:
                continue
            total += held
            sql_total += in_sql
            outbound_total += min(held - in_sql, work.outbound.overlap(lease.obtained_ns, lease.ended_ns))
            non_sql_by_route[request.route] += held - in_sql
    top = min(non_sql_by_route, key=lambda route: (-non_sql_by_route[route], route), default=None)
    return HoldTime(total, sql_total, outbound_total, top if top and non_sql_by_route[top] else None)


def _window_doubts(snapshot: Snapshot, timeouts: tuple[Owner, ...]) -> list[str]:
    """Why every data source is undecided: a missing event can be a timeout, or a pool that was full."""
    found = {
        "a checkout timed out, and SQLAlchemy does not report at which pool": timeouts,
        "exceptions are not available": not snapshot.available("exception"),
        CLEARED: snapshot.cleared_events,
        SUSPENDED: snapshot.http_suspended,
        DROPPED: snapshot.status.get("droppedEvents"),
    }
    return [*snapshot.pools.gaps, *(reason for reason, holds in found.items() if holds)]


class InUse(NamedTuple):
    """Connections in use over the recorded time; None: the record has gaps."""

    mean: float | None = None
    p99: int | None = None


def in_use(snapshot: Snapshot, demand: Demand, measurement: Measurement) -> InUse:
    """``sweepIntervals``: the time-weighted mean and 99th percentile. Only the sizing report shows them, so ``analyse``
    does not pay for them.

    The journal evicts the oldest releases first, so after an eviction only the time since the oldest release it still
    has is complete. BootUI measures the whole window then."""
    held = [lease for lease in demand.held if not lease.reserved]
    if not held or snapshot.unsampled or snapshot.open_connections.overflowed or GAPS.intersection(measurement.doubts):
        return InUse()
    since = min(lease.ended_ns if snapshot.status.get("evictedEvents") else lease.obtained_ns for lease in held)
    spans = [(max(since, lease.obtained_ns), lease.ended_ns) for lease in held]
    edges = sorted(edge for start, end in spans for edge in ((start, 1), (end, -1)))
    at_level: Counter[int] = Counter()
    level, total = 0, edges[-1][0] - since
    for at, step in edges:
        at_level[level] += at - since
        level, since = level + step, at
    if not total:
        return InUse()
    levels = sorted(at_level)
    reached = accumulate(at_level[n] for n in levels)
    p99 = next(n for n, spent in zip(levels, reached, strict=True) if spent >= total * 0.99)
    return InUse(sum(n * spent for n, spent in at_level.items()) / total, p99)


def _measured(snapshot: Snapshot, demand: Demand, works: dict[str, _Work], window_doubts: list[str]) -> Measurement:
    named = (facts for facts in snapshot.pools.known if facts.data_source == demand.data_source)
    pools = tuple(facts for facts in named if demand.pool is None or facts.number == demand.pool)
    doubts = [doubt for facts in pools for doubt in facts.doubts] if pools else ["its pool is not known"]
    completed = [lease for lease in demand.held if not lease.still_open]
    return Measurement(
        data_source=demand.data_source,
        pools=pools,
        doubts=tuple(dict.fromkeys([*doubts, *window_doubts])),
        completed=sum(not lease.reserved for lease in completed),
        in_flight=len(demand.held) - len(completed),
        connect_errors=demand.connect_errors,
        hold=(
            _hold_time(demand.source, completed, works)
            if snapshot.available("sql") and snapshot.sql_capture_complete
            else HoldTime()
        ),
        most_per_request=max((most_at_once(_spans(leases)) for leases in _by_request(demand.held).values()), default=1),
        leaked=snapshot.open_connections.leaked.get(demand.data_source, 0),
    )


def _works(demands: Iterable[Demand]) -> dict[str, _Work]:
    works: dict[str, _Work] = {}
    for demand in demands:
        for request_id, leases in _by_request(demand.held).items():
            work = works.setdefault(request_id, _Work(leases[0].request))
            work.held[demand.source] = _Merged(_spans(leases))
    return works


class _Collector:
    """``collectEvents``: each data source's connections and failed connects, and the timeouts."""

    def __init__(self, snapshot: Snapshot, by_pool: bool) -> None:
        self.snapshot = snapshot
        self.by_pool = by_pool
        self.demands: dict[Source, Demand] = {}
        self.touched: set[str] = set()
        self.unplaced = 0
        self.reserved_timeouts = 0

    @cached_property
    def requests(self) -> dict[str, Request]:
        """Each request with its work, joined only once a connection or a timeout needs it."""
        return {r.request_id: r for r in project_requests(self.snapshot, "sql", "rest-client", "ai")}

    def _demand(self, data_source: str, pool: int | None) -> Demand:
        key = (data_source, pool if self.by_pool else None)
        if (demand := self.demands.get(key)) is None:
            demand = self.demands[key] = Demand(*key)
        return demand

    def _owner(self, event: dict[str, object]) -> Owner:
        owner = self.snapshot.request_index.owner(event)
        if owner is None:
            return text_or_none(event.get("requestId")), None
        request = self.requests.get(owner.request_id)
        if request is not None:
            self.touched.add(request.request_id)
        return owner.request_id, request

    def connection(self, event: dict[str, object], reserved: bool) -> None:
        name, pool = text_or_none(event.get("dataSource")), count(event.get("poolNumber"))
        if name is not None and event.get("failed"):
            self._demand(name, pool).connect_errors += 1
            self._owner(event)  # its request is counted, as BootUI's
            return
        obtained, took = count(event.get("checkoutNanos")), count(event.get("durationNanos"))
        if name is None or obtained is None or took is None or obtained < 0 or took < 0:
            self.unplaced += 1
            return
        request_id, request = self._owner(event)
        index = self.snapshot.request_index
        # that of a request that sampling left out was kept only because it was slow
        reserved = reserved or (request is None and index.owner(event) is not None)
        statements = count(event.get("statements"))
        self._demand(name, pool).held.append(
            Held(
                obtained,
                obtained + took,
                -1 if statements is None else statements,
                request_id,
                request,
                False,
                reserved,
            )  # fmt: skip
        )

    def open_leases(self) -> None:
        """A lease that ended after the leases were read and before the journal was is already among the events."""
        opened = self.snapshot.open_connections
        ended = {(demand.data_source, held.obtained_ns) for demand in self.demands.values() for held in demand.held}
        for lease in opened.leases:
            if lease.data_source is None or opened.at_ns < lease.obtained_ns:
                continue
            if (lease.data_source, lease.obtained_ns) not in ended:
                request = self.requests.get(lease.request_id or "")
                self._demand(lease.data_source, lease.pool).held.append(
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


def analyse(snapshot: Snapshot, by_pool: bool = False) -> Analysis:
    """What was recorded of each data source; ``by_pool``: of each pool that had its name."""
    collector = _Collector(snapshot, by_pool)
    reserved = snapshot.reserved.get("connection", 0)
    for position, event in enumerate(snapshot.records.get("connection", ())):
        collector.connection(event, position < reserved)
    collector.open_leases()
    demands, timeouts = collector.demands.values(), tuple(collector.timeouts())
    window_doubts = _window_doubts(snapshot, timeouts)
    works = _works(demands)
    return Analysis(
        tuple((d, _measured(snapshot, d, works, window_doubts)) for d in demands),
        timeouts,
        collector.reserved_timeouts,
        frozenset(collector.touched),
        collector.unplaced,
    )
