"""The connection pool sizing report (BootUI ``PoolSizingRecommendationService``, v2.8.0).

BootUI decides from each checkout's wait and from the pool that timed out. SQLAlchemy reports neither, so sharpit never
proposes a size: a value that is not observed is null, and a pool at which a caller may have waited stays undecided, for
the reasons ``Measurement.doubts`` gives. See ``docs/decisions/connection-pool-evidence.md``.

A row is about the pool an engine uses now. ``Engine.dispose()`` and an engine made again leave the data source name
with another pool, so evidence is matched by the pool's number. What is known of an earlier pool is said to be that
pool's.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cached_property

from sharpit.engine.collectors.insights.pool_demand import (
    GAPS,
    Analysis,
    Demand,
    HoldTime,
    Measurement,
    analyse,
    in_use,
)
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted
from sharpit.engine.sqla.leases import CLASS_UNKNOWN, FULL, MAX_LEAKS, SUSPENDED, UNSEEN, PoolFacts

INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
NO_RESIZE_NEEDED = "NO_RESIZE_NEEDED"
SHORTEN_HOLD_TIME_FIRST = "SHORTEN_HOLD_TIME_FIRST"
MIN_SAMPLE_CHECKOUTS = 20
FRAMEWORK = "fastapi"  # the platform the panels report names

CHANGED = "The runtime journal changed during this read. Refresh to try again."
PAUSED = "Runtime journal recording is paused, for example by low-footprint mode, so no checkout is recorded."
NO_WAIT = "SQLAlchemy does not report how long a checkout waited."
WITHHELD = (
    "Under METADATA_ONLY exposure (SHARPIT_EXPOSE_VALUES) recorded checkouts are withheld, so they are neither counted "
    "nor assigned to a pool. More traffic does not change that."
)
UNTIL_RESTART = (
    "What is known of an earlier pool is kept: until the application restarts, this data source is not reported as "
    "needing no resize."
)
LIMITATIONS = (
    "Local development traffic may not match production concurrency, query mix, or network latency.",
    "This process only: every worker process has a pool of its own, so the database server can see workers × this "
    "maximum. Compare that, together with other replicas and external poolers (such as PgBouncer), with the server's "
    "connection limit (`DB-POOL-002`, which also counts one process).",
    f"{NO_WAIT} A wait while connection attempts were failing is not seen, and the most connections seen in use at "
    "once is a lower bound over the life of the pool.",
    "Connections that do not come from a SQLAlchemy pool, such as those of `asyncpg.create_pool`, `psycopg_pool` or "
    "`oracledb.create_pool`, are not seen.",
)
OBSERVED = (
    "captureActive", "staleOrIncomplete", "completedCheckouts", "inFlightCheckouts", "poolTimeoutFailures",
    "connectionErrors", "unclassifiedFailures", "peakActiveConnections", "p99ActiveConnections",
    "meanActiveConnections", "peakQueuedWaiters", "p99QueueWaitMs", "maxTimeoutWaitMs", "nonSqlHoldPercent",
    "outboundCallHoldPercent", "maxConcurrentConnectionsPerRequest",
)  # fmt: skip
CONFIGURATION: dict[str, object] = {
    "framework": FRAMEWORK,
    "mappingVerified": False,
    "propertyKey": None,
    "snippet": None,
    "mappingNote": "The limit is set where the engine is created: `create_engine(pool_size=…, max_overflow=…)`. The "
    "setting an application reads it from is not known.",
    "reloadRequirement": "Requires an application restart for the updated pool size to take effect.",
}


@dataclass(frozen=True)
class Capture:
    """``CaptureContext``: whether checkouts are recorded now, and what a running capture misses."""

    inactive_reason: str | None = None
    paused: bool = False
    limitation: str | None = None
    withheld: bool = False  # the exposure shows no value of a recorded event


@dataclass(frozen=True)
class _Pool:
    name: str
    snapshot: Snapshot
    capture: Capture
    analysis: Analysis | None  # None: checkouts are not recorded

    @cached_property
    def current(self) -> tuple[PoolFacts, ...]:
        """The pools in use under this name: one, or none that could be read."""
        return tuple(f for f in self.snapshot.pools.known if f.current and f.data_source == self.name)

    @cached_property
    def recorded(self) -> tuple[tuple[Demand, Measurement], ...]:
        """What was recorded of every pool that had this name."""
        return (
            tuple(pair for pair in self.analysis.demands if pair[0].data_source == self.name) if self.analysis else ()
        )

    @cached_property
    def measured(self) -> tuple[Demand, Measurement] | None:
        """What was recorded of the pool in use now."""
        facts = self.facts
        return next((pair for pair in self.recorded if facts and pair[0].pool == facts.number), None)

    @property
    def earlier_checkouts(self) -> int:
        return sum(m.completed + m.in_flight for d, m in self.recorded if self.facts and d.pool != self.facts.number)

    @property
    def earlier_doubts(self) -> tuple[str, ...]:
        earlier = (f for f in self.snapshot.pools.known if f.data_source == self.name and not f.current)
        found = dict.fromkeys(doubt for facts in earlier for doubt in facts.doubts)
        return tuple(f"at an earlier pool of this data source, {doubt}" for doubt in found)

    @property
    def measurement(self) -> Measurement | None:
        return self.measured[1] if self.measured else None

    @property
    def facts(self) -> PoolFacts | None:
        return self.current[0] if len(self.current) == 1 else None

    @property
    def maximum(self) -> int | None:
        return self.facts.maximum if self.facts else None

    @property
    def leaked(self) -> int:
        """By the pool in use now; by every pool of this name when none could be read."""
        numbers = {facts.number for facts in self.current}
        return sum(n for number, n in self._leaks if not numbers or number in numbers)

    @property
    def leaked_earlier(self) -> int:
        return sum(n for _, n in self._leaks) - self.leaked

    @cached_property
    def _leaks(self) -> list[tuple[int | None, int]]:
        return [
            (leak.pool, leak.connections)
            for leak in self.snapshot.open_connections.leaks
            if leak.data_source == self.name
        ]

    @property
    def timeouts(self) -> int:
        return len(self.analysis.timeouts) if self.analysis else 0

    @property
    def alone(self) -> bool:
        """No other pool was observed in this process, so a timeout was this one's."""
        pools = self.snapshot.pools
        return pools.known == self.current and len(self.current) == 1 and not pools.left_out

    @property
    def counted(self) -> bool:
        """Whether the recorded checkouts of this pool can be told: an event without a name can be any pool's."""
        nameless = self.measured is None and self.analysis is not None and self.analysis.unplaced > 0
        return self.analysis is not None and self.facts is not None and not nameless


@dataclass(frozen=True)
class _Decision:
    status: str
    summary: str
    explanation: str


def _insufficient(summary: str, explanation: str) -> _Decision:
    return _Decision(INSUFFICIENT_EVIDENCE, summary, explanation)


def _share(part: int, hold: HoldTime) -> int | None:
    return round(100 * part / hold.total_ns) if hold.total_ns else None


def _timed_out(pool: _Pool) -> str:
    return f"At least {counted(pool.timeouts, 'checkout')}"  # a timeout nobody logged is not recorded


def _not_recorded(pool: _Pool) -> _Decision | None:
    if pool.analysis is not None:
        return None
    if pool.capture.paused:
        return _insufficient(
            "Insufficient live evidence (capture paused).",
            f"{PAUSED} Resume recording and exercise representative traffic before evaluating pool size.",
        )
    return _insufficient("Insufficient evidence (capture inactive).", pool.capture.inactive_reason or "")


def _no_maximum(pool: _Pool) -> _Decision | None:
    if len(pool.current) > 1:
        return _insufficient(
            "Insufficient evidence.",
            "Several pools have this name, so recorded checkouts cannot be told apart.",
        )
    if pool.maximum is not None:
        return None
    if pool.facts is None:
        text = "The pool could not be read, so its limit is not known"
    elif CLASS_UNKNOWN in pool.facts.doubts:
        text = "The class of this pool is not known, so its limit is not known"
    else:
        text = "This pool has no limit to size: its class or its settings bound no connections"
    return _insufficient(
        "Insufficient evidence.", f"{text}, and recorded checkouts cannot be compared against pool capacity."
    )


def _no_checkout(pool: _Pool) -> _Decision | None:
    if pool.measured is not None:
        return None
    if pool.analysis and (unplaced := pool.analysis.unplaced):
        return _insufficient(
            "Insufficient evidence (checkouts that cannot be assigned to a pool).",
            f"{counted(unplaced, 'connection event')} {_were(unplaced)} recorded without a data source name or "
            "checkout time, so they cannot be assigned to this pool, and whether it was used is not known.",
        )
    return _insufficient(
        "Insufficient evidence (no checkouts recorded).",
        "No checkout was recorded for this pool in the retained window; exercise representative traffic before "
        "evaluating pool size.",
    )


def _were(n: int) -> str:
    return "was" if n == 1 else "were"


def _leak(pool: _Pool) -> _Decision | None:
    """BootUI asks for pressure beside the leak; sharpit cannot see pressure, and a leak names its pool."""
    if not pool.leaked:
        return None
    return _Decision(
        SHORTEN_HOLD_TIME_FIRST,
        "Shorten connection hold time before increasing capacity.",
        f"{_unclosed(pool.leaked, 'this pool')}: fix unclosed connection leaks before raising the pool size.",
    )


def _long_holds(pool: _Pool) -> _Decision | None:
    """A pool of one connection is full whenever it is used, so its hold time explains nothing. A lost SQL event would
    make the time outside SQL look longer."""
    measurement = pool.measurement
    if measurement is None or not pool.timeouts or not pool.alone or pool.maximum == 1:
        return None
    hold = measurement.hold
    if hold.non_sql_ns <= hold.sql_ns or GAPS.intersection(measurement.doubts):
        return None
    led_by = f" (led by `{hold.top_non_sql_route}`)" if hold.top_non_sql_route else ""
    full = " The pool was full at least once since it was first observed." if FULL in measurement.doubts else ""
    return _Decision(
        SHORTEN_HOLD_TIME_FIRST,
        "Shorten connection hold time before increasing capacity.",
        f"{_timed_out(pool)} timed out, and no other pool was observed in this process, while connections spent "
        f"{_share(hold.non_sql_ns, hold)}% of SQL-qualified hold time outside SQL execution{led_by}: shorten "
        f"transaction or remote-call hold time before raising the pool size.{full} A session dependency with `yield` "
        "holds its connection for the whole handler, also while the handler awaits a remote call.",
    )


def _unclosed(leaked: int, whose: str) -> str:
    return f"{counted(leaked, 'connection')} of {whose} {_were(leaked)} garbage-collected without close()"


def _earlier_leak(pool: _Pool) -> str:
    least = "At least " if pool.snapshot.open_connections.leaks_lost else ""
    return f"{least}{_unclosed(pool.leaked_earlier, 'earlier pools of this data source')}."


def _leaked_before(pool: _Pool) -> _Decision | None:
    """The leak is not this pool's, but the code that leaked can still run."""
    if not pool.leaked_earlier:
        return None
    return _insufficient(
        "Insufficient evidence (an earlier pool leaked connections).",
        f"{_earlier_leak(pool)} No leak of the pool in use now was seen. Fix unclosed connection leaks before drawing "
        f"a sizing conclusion. {UNTIL_RESTART}",
    )


def _undecided(pool: _Pool) -> _Decision | None:
    doubts = (*(pool.measurement.doubts if pool.measurement else ()), *pool.earlier_doubts)
    if not doubts:
        return None
    return _insufficient(
        "Insufficient evidence (a wait is not ruled out).",
        f"Whether a caller waited for a connection is not known: {'; '.join(doubts)}. {NO_WAIT}"
        + (f" {UNTIL_RESTART}" if pool.earlier_doubts else ""),
    )


def _enough_checkouts(pool: _Pool) -> _Decision:
    completed = pool.measurement.completed if pool.measurement else 0
    seen = f"at least {pool.facts.most if pool.facts else 0} of {pool.maximum} connections seen in use at once"
    if completed < MIN_SAMPLE_CHECKOUTS:
        return _insufficient(
            f"Insufficient traffic sample ({completed} of {MIN_SAMPLE_CHECKOUTS} checkouts).",
            f"Only {counted(completed, 'completed checkout')} {_were(completed)} recorded ({seen}); "
            f"record at least {MIN_SAMPLE_CHECKOUTS} checkouts under representative concurrency before drawing a "
            "sizing conclusion.",
        )
    return _Decision(
        NO_RESIZE_NEEDED,
        "No resize needed under observed traffic.",
        f"Across {completed} recorded checkouts ({seen}), no checkout timeout was retained and the pool was not seen "
        f"full. {NO_WAIT} Absence of contention in this local window does not prove the pool is sized for production "
        "peak load or justify shrinking unused capacity.",
    )


_RULES: tuple[Callable[[_Pool], _Decision | None], ...] = (
    _not_recorded, _no_maximum, _leak, _no_checkout, _long_holds, _leaked_before, _undecided,
)  # fmt: skip


def _decide(pool: _Pool) -> _Decision:
    return next((decision for rule in _RULES if (decision := rule(pool))), None) or _enough_checkouts(pool)


def _lossy(pool: _Pool) -> bool:
    snapshot, status = pool.snapshot, pool.snapshot.status
    return bool(
        status.get("evictedEvents")
        or status.get("droppedEvents")
        or snapshot.cleared_events
        or snapshot.unsampled
        or snapshot.http_suspended
        or SUSPENDED in snapshot.pools.gaps
        or snapshot.open_connections.overflowed
        or snapshot.open_connections.leaks_lost
        or any(UNSEEN in facts.doubts for facts in snapshot.pools.known if facts.data_source == pool.name)
    )


def _counts(pool: _Pool) -> dict[str, object]:
    """What was recorded of the checkouts. Null: not measured. Zero: the record is there and holds none."""
    if pool.measured is None or not pool.counted:
        none_recorded = 0 if pool.counted else None
        counts = ("completedCheckouts", "inFlightCheckouts", "connectionErrors")
        return dict.fromkeys(counts, none_recorded)
    demand, measurement = pool.measured
    hold, (mean, p99) = measurement.hold, in_use(pool.snapshot, demand, measurement)
    in_requests = any(lease.request_id for lease in demand.held)
    return {
        "completedCheckouts": measurement.completed,
        "inFlightCheckouts": measurement.in_flight,
        "connectionErrors": measurement.connect_errors,
        "p99ActiveConnections": p99,
        "meanActiveConnections": None if mean is None else round(mean, 2),
        "nonSqlHoldPercent": _share(hold.non_sql_ns, hold),
        "outboundCallHoldPercent": _share(hold.outbound_ns, hold) if hold.outbound_ns else None,  # AI calls only
        "maxConcurrentConnectionsPerRequest": measurement.most_per_request if in_requests else None,
    }


def _observed(pool: _Pool) -> dict[str, object]:
    """``PoolSizingObservedDto``: what SQLAlchemy does not report stays null. A timeout names no pool, so the texts give
    the count of the process."""
    return {
        **dict.fromkeys(OBSERVED),
        "captureActive": pool.analysis is not None,
        "staleOrIncomplete": bool(pool.leaked or pool.leaked_earlier) or _lossy(pool),
        "peakActiveConnections": pool.facts.most if pool.analysis and pool.facts and pool.maximum else None,
        **_counts(pool),
    }


def _window_limitations(pool: _Pool) -> list[str]:
    snapshot, status = pool.snapshot, pool.snapshot.status
    limitations: list[str] = []
    evicted, dropped = status.get("evictedEvents", 0), status.get("droppedEvents", 0)
    if evicted or dropped:
        limitations.append(
            f"The runtime journal evicted {counted(evicted, 'older event')} and dropped {dropped} at admission; a "
            "connection that it kept only because it was held long is not counted."
        )
    if snapshot.unsampled:
        limitations.append(
            f"Request sampling left out {counted(snapshot.unsampled, 'request')}, whose routine checkouts are not in "
            "these figures."
        )
    if snapshot.open_connections.overflowed:
        limitations.append(
            "In-flight open-connection tracking reached its 4,096-lease cap; active concurrency is a lower bound."
        )
    if pool.capture.withheld:
        limitations.append(WITHHELD)
    if pool.capture.limitation:
        limitations.append(pool.capture.limitation)
    if pool.timeouts:
        limitations.append(
            f"{_timed_out(pool)} of this process timed out. SQLAlchemy does not report at which pool, so no pool's "
            "figures count them."
        )
    if pool.analysis and pool.analysis.unplaced:
        limitations.append(
            f"{counted(pool.analysis.unplaced, 'connection event')} had no data source name or checkout time, and no "
            "pool's figures count them."
        )
    return limitations


def _pool_limitations(pool: _Pool) -> list[str]:
    snapshot = pool.snapshot
    limitations: list[str] = []
    if pool.leaked:
        limitations.append(f"{_unclosed(pool.leaked, 'this pool' if pool.facts else 'this data source')}.")
    elif others := len({leak.data_source for leak in snapshot.open_connections.leaks} - {pool.name}):
        limitations.append(
            f"Connections of {counted(others, 'other data source')} were garbage-collected without close()."
        )
    if pool.leaked_earlier:
        limitations.append(_earlier_leak(pool))
    if snapshot.open_connections.leaks_lost:
        limitations.append(
            f"More than {MAX_LEAKS:,} replaced pools leaked connections, and the oldest records were given up: a leak "
            "of an earlier pool can be missing here."
        )
    if earlier := pool.earlier_checkouts:
        limitations.append(
            f"{counted(earlier, 'recorded checkout')} {'is' if earlier == 1 else 'are'} of earlier pools of this data "
            "source, since replaced or discarded, and not in these figures."
        )
    if pool.facts and pool.facts.local:
        limitations.append(
            "The database runs on this machine, so recorded hold times include shared host CPU contention."
        )
    return limitations


def _measured_limitations(measurement: Measurement) -> list[str]:
    limitations: list[str] = []
    if (most := measurement.most_per_request) >= 2:
        limitations.append(
            f"At least one request held {most} connections at the same time (`connections-per-request`). sharpit does "
            "not tell nested checkouts from parallel work, such as `asyncio.gather`: verify which it is before raising "
            "the pool size."
        )
    if measurement.connect_errors:
        limitations.append(f"Excluded {counted(measurement.connect_errors, 'failed connect')} from the checkouts.")
    if measurement.hold.total_ns:
        limitations.append(
            "Outbound HTTP calls are not recorded, so the share of the hold time in outbound calls covers AI calls "
            "only."
        )
    return limitations


def _validation_steps(pool: _Pool, status: str) -> list[str]:
    steps: list[str] = []
    if pool.capture.paused:
        steps.append(
            "Resume recording from low-footprint mode (`sharpit low-footprint disable`) and exercise representative "
            "traffic."
        )
    if status == SHORTEN_HOLD_TIME_FIRST:
        return [
            *steps,
            "Inspect `pool-demand` and `connections-per-request` in Runtime Insights to shorten transaction scope, fix "
            "unclosed leaks, or eliminate nested checkouts first.",
            "Re-run the same steady-state workload and re-check pool sizing before raising the pool size.",
        ]
    return [
        *steps,
        "Traffic is not counted under METADATA_ONLY exposure. The default, MASKED, counts it; SHARPIT_EXPOSE_VALUES is "
        "read when the application starts."
        if pool.capture.withheld
        else "Drive representative concurrent traffic against the application, then refresh Pool sizing or inspect "
        "Runtime Insights.",
        "Keep the pool size unchanged unless qualified contention evidence justifies a controlled experiment.",
    ]


def _maximum_text(pool: _Pool) -> str:
    if pool.maximum is not None:
        return str(pool.maximum)
    return "none" if pool.facts and CLASS_UNKNOWN not in pool.facts.doubts else "unknown"


def _row(pool: _Pool, observation_id: str | None) -> dict[str, object]:
    decision = _decide(pool)
    return {
        "beanName": pool.name,
        "poolName": pool.name,
        "canonicalDataSource": pool.name,
        "implementation": "SQLAlchemy",
        "currentMaximumPoolSize": pool.maximum,
        "currentMinimumIdle": None,
        "connectionTimeoutMs": pool.facts.timeout_ms if pool.facts else None,
        "status": decision.status,
        "candidateMaximumPoolSize": None,
        "candidateIsLowerBound": False,
        "headline": f"Current maximum: {_maximum_text(pool)} · {decision.summary}",
        "explanation": decision.explanation,
        "runtimeInsightsObservationId": observation_id if pool.timeouts else None,
        "observed": _observed(pool),
        "simulated": None,
        "configuration": dict(CONFIGURATION),
        "limitations": [
            *LIMITATIONS,
            *_window_limitations(pool),
            *_pool_limitations(pool),
            *(_measured_limitations(pool.measurement) if pool.measurement and pool.counted else ()),
        ],
        "validationSteps": _validation_steps(pool, decision.status),
    }


def sizing_report(
    snapshot: Snapshot, names: Sequence[str] | None, capture: Capture, *, insights_available: bool, observation_id: str
) -> dict[str, object]:
    """``PoolSizingReportDto`` for the pools called ``names``; None: SQLAlchemy is not there. ``observation_id``: the
    ``pool-demand`` observation, which exists while the window holds a timeout."""
    analysis = (
        analyse(snapshot, by_pool=True) if names and capture.inactive_reason is None and not capture.paused else None
    )
    linked = observation_id if insights_available else None
    return {
        "poolLibraryPresent": names is not None,
        "framework": FRAMEWORK,
        "runtimeInsightsAvailable": insights_available,
        "total": len(names or ()),
        "pools": [_row(_Pool(name, snapshot, capture, analysis), linked) for name in names or ()],
    }
