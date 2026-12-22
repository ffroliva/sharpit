"""``pool-demand``: BootUI ``E/insights/PoolDemand.java`` at v2.8.0, on what SQLAlchemy lets sharpit observe.

A data source is reported when at least one checkout ran into the pool's timeout and every other pool is excluded as
the one that timed out. The other timeouts are one finding without a data source, which names the pools left. BootUI's
second trigger, a 99th-percentile wait above 50 ms at a full pool, needs the wait of each checkout, which SQLAlchemy
does not report. A pool that was full without a recorded timeout is therefore counted as undecided, never as free of
waits. The measurement and its limits are in ``insights/pool_demand.py``.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.pool_demand import (
    Analysis,
    Demand,
    Measurement,
    Suspects,
    Unowned,
    analyse,
)
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, median, millis

KIND = "pool-demand"
TITLE = "Connection pool demand"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"connection"})
# without BootUI's "rest-client": sharpit records none, and it only names a part of the hold time (``_limitations``)
OPTIONAL_READS: frozenset[str] = frozenset({"sql", "transaction", "ai", "exception"})
USES_REQUESTS = False  # a pool's demand is the process's: without requests its rows are only unattributed
IMPLEMENTED = True

COLUMNS = ["Route or source", "Checkouts", "Timeouts", "Median hold (ms)"]
UNATTRIBUTED = "Unattributed / background"
UNKNOWN_POOL = "Unknown connection pool"
AT_LEAST = "The number of timeouts is a minimum: one that the application handles without logging it is not recorded."
UNSEEN = (
    "A pool that sharpit did not observe cannot be excluded: one of an unregistered engine with no pool event since "
    "the capture began, one that was full only while a connect failed without a SQLAlchemy event, or one of another "
    "process that passed its error on."
)
UNKNOWN_WAITS = (
    "SQLAlchemy does not report how long a checkout waited, so the waits of the other checkouts are unknown and no "
    "larger pool is simulated."
)
VISIBLE = (
    "Counts only connections taken from this process's SQLAlchemy pools; direct driver connections, other processes "
    "and external poolers (such as PgBouncer) are outside visibility."
)
MAX_ROUTES = 10
MAX_SUSPECTS = 10


def _sentence(m: Measurement) -> str:
    limits = ""
    if m.facts is not None and m.facts.maximum is not None:
        limits = f", with the pool limited to {counted(m.facts.maximum, 'connection')}"
        limits += f" and a pool timeout of {m.facts.timeout_ms} ms"
    return f"`{m.data_source}`: at least {counted(m.timeouts, 'checkout')} timed out{limits}."


def _checks(m: Measurement) -> list[str]:
    checks: list[str] = []
    hold = m.hold
    if hold.non_sql_ns > hold.sql_ns:
        led_by = f"led by `{hold.top_non_sql_route}`; " if hold.top_non_sql_route else ""
        outbound = "including outbound remote/AI calls; " if hold.outbound_ns else ""
        checks.append(
            f"Connections spent {round(100 * hold.non_sql_ns / hold.total_ns)}% of their SQL-qualified hold time "
            f"outside SQL execution ({led_by}{outbound}check the Transactions panel to shorten lease time before "
            "growing the pool)."
        )
    checks.append(
        "Verify whether this workload and concurrency match expected traffic, and check `DB-POOL-002` before raising "
        "`pool_size` or `max_overflow` against the database server's connection limit."
    )
    if m.most_per_request >= 2:
        checks.append(
            f"At least one request held {m.most_per_request} connections of `{m.data_source}` simultaneously "
            "(`connections-per-request`); verify whether those checkouts were nested (which risks hold-and-wait "
            f"deadlock unless `pool >= threads * ({m.most_per_request - 1}) + 1`) or independent parallel work."
        )
    return checks


def _limitations(snapshot: Snapshot, m: Measurement) -> list[str]:
    limitations = [
        f"{AT_LEAST} A timeout names no pool. This one is named because every other observed pool is excluded: it had "
        "a free connection until the timeout was recorded, it cannot time out, or it no longer existed.",
        UNSEEN,
        UNKNOWN_WAITS,
        VISIBLE,
    ]
    if m.facts is not None and m.facts.local:
        limitations.append(
            "The database runs on this machine, so recorded hold times include shared host CPU contention."
        )
    if m.hold.non_sql_ns > m.hold.sql_ns:
        limitations.append(
            "Outbound HTTP calls are not recorded, so the hold time outside SQL does not say how much of it they took."
        )
    if m.connect_errors:
        limitations.append(f"Excluded {counted(m.connect_errors, 'failed connect')} from the timeouts.")
    limitations += _lost_events(snapshot)
    if snapshot.open_connections.overflowed:
        limitations.append(
            "In-flight open-connection tracking reached its 4,096-lease cap; active concurrency is a lower bound."
        )
    if m.leaked:
        limitations.append(
            f"{counted(m.leaked, 'borrowed connection')} {'was' if m.leaked == 1 else 'were'} garbage-collected "
            "without close()."
        )
    return limitations


def _lost_events(snapshot: Snapshot) -> list[str]:
    evicted, dropped = snapshot.status.get("evictedEvents", 0), snapshot.status.get("droppedEvents", 0)
    if not evicted and not dropped:
        return []
    return [f"The runtime journal evicted {evicted} events and dropped {dropped} at admission."]


def _rows(demand: Demand) -> list[list[str]]:
    holds: dict[str, list[int]] = {}
    timeouts: dict[str, int] = {}
    for held in demand.held:
        if not held.still_open:
            route = held.request.route if held.request else UNATTRIBUTED
            holds.setdefault(route, []).append(held.ended_ns - held.obtained_ns)
    for _, request in demand.timeouts:
        route = request.route if request else UNATTRIBUTED
        timeouts[route] = timeouts.get(route, 0) + 1
    ranked = sorted({*holds, *timeouts}, key=lambda route: (-timeouts.get(route, 0), route))
    return [
        [
            route,
            str(len(holds.get(route, ())) + timeouts.get(route, 0)),
            str(timeouts.get(route, 0)),
            millis(median(holds[route])) if route in holds else "—",
        ]
        for route in ranked[:MAX_ROUTES]
    ]


def _exemplars(demand: Demand) -> list[str]:
    """At most two requests that timed out, then those that held a connection longest; three in all."""
    timed_out = list(dict.fromkeys(request.request_id for _, request in demand.timeouts if request))[:2]
    longest = sorted((h for h in demand.held if h.request), key=lambda h: h.obtained_ns - h.ended_ns)
    return list(dict.fromkeys([*timed_out, *(h.request.request_id for h in longest if h.request)]))[:3]


def _units(demand: Demand) -> tuple[int, int]:
    """The requests that asked for a connection, and those of them that timed out."""
    timed_out = {request_id for request_id, _ in demand.timeouts if request_id}
    units = timed_out | {held.request_id for held in demand.held if held.request_id}
    return max(1, len(units)), max(1, len(timed_out))


def _finding(snapshot: Snapshot, demand: Demand, m: Measurement) -> Finding:
    eligible, affected = _units(demand)
    return Finding(
        key=m.data_source, subject=m.data_source, sufficient=True, sentence=_sentence(m), eligible=eligible,
        affected=affected, what_to_check=_checks(m), exemplar_request_ids=_exemplars(demand), columns=COLUMNS,
        rows=_rows(demand), limitations=_limitations(snapshot, m),
    )  # fmt: skip


def _suspected(suspects: Suspects) -> str:
    left = [f"`{name}`" for name in sorted(suspects.names)[:MAX_SUSPECTS]]
    if more := len(suspects.names) - len(left):
        left.append(counted(more, "other data source"))
    if suspects.unregistered:
        left.append("a pool of an engine that is not registered")
    if suspects.unseen:
        left.append("a pool that sharpit did not observe")
    return ", ".join(left)


def _unowned_finding(snapshot: Snapshot, unowned: Unowned) -> Finding:
    """BootUI always has the data source; here a timeout names none, so the finding says which cannot be excluded."""
    demand = Demand(UNKNOWN_POOL, timeouts=unowned.timeouts)
    eligible, affected = _units(demand)
    return Finding(
        key=UNKNOWN_POOL,
        subject=UNKNOWN_POOL,
        sufficient=True,
        sentence=(
            f"At least {counted(len(unowned.timeouts), 'checkout')} timed out, and which connection pool it was is not "
            f"known. Not excluded: {_suspected(unowned.suspects)}."
        ),
        eligible=eligible,
        affected=affected,
        what_to_check=[
            "Check which engine the routes below use, and pass every engine to `install(engines=[...])` so that its "
            "pool has a name here.",
            "Check `DB-POOL-002` before raising `pool_size` or `max_overflow` against the database server's connection "
            "limit.",
        ],
        exemplar_request_ids=_exemplars(demand),
        columns=COLUMNS,
        rows=_rows(demand),
        limitations=[
            f"{AT_LEAST} A timeout names no pool, and a pool is named only when every other one is excluded. A pool "
            "that was full at any time before the timeout was recorded is not excluded.",
            UNSEEN,
            UNKNOWN_WAITS,
            VISIBLE,
            *_lost_events(snapshot),
        ],
    )


def _uncounted(analysis: Analysis) -> str | None:
    waits = [m.waits for _, m in analysis.demands]
    clear = waits.count("none")
    judged = (
        f"{counted(clear, 'data source')} never had every connection in use, or had no pool limit." if clear else ""
    )
    parts: list[str] = []
    if unknown := waits.count("unknown"):
        parts.append(
            f"{counted(unknown, 'data source')} reached the pool's limit or could not be followed throughout, so "
            "whether a checkout waited is unknown (SQLAlchemy does not report it)"
        )
    if analysis.unplaced:
        parts.append(f"{counted(analysis.unplaced, 'connection event')} had no data source name or checkout time")
    gaps = "; ".join(parts) + "." if parts else ""
    return f"{judged} {gaps}".strip() or None  # apart: ``agent_view`` reads the first as judged, the second as a gap


def evaluate(snapshot: Snapshot) -> Evaluation:
    analysis = analyse(snapshot)
    decided = [(demand, m) for demand, m in analysis.demands if m.waits != "unknown"]
    unowned = analysis.unowned
    touched = {h.request.request_id for demand, _ in decided for h in demand.held if h.request}
    timeouts = [timeout for demand, _ in decided for timeout in demand.timeouts] + unowned.timeouts
    touched |= {request.request_id for _, request in timeouts if request}
    findings = [_finding(snapshot, demand, m) for demand, m in decided if m.waits == "timed-out"]
    if unowned.timeouts:
        findings.append(_unowned_finding(snapshot, unowned))
    return Evaluation(len(touched), findings, _uncounted(analysis), has_eligible_work=bool(decided or findings))
