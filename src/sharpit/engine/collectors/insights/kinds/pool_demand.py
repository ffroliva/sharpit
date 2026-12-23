"""``pool-demand``: BootUI ``E/insights/PoolDemand.java`` at v2.8.0, on what SQLAlchemy lets sharpit observe.

BootUI reports each data source whose checkouts ran into the pool's timeout. SQLAlchemy does not say which pool a
timeout came from, so sharpit reports the timeouts of the process in one finding, beside the facts of each known pool.
BootUI's second trigger, a 99th-percentile wait above 50 ms at a full pool, needs the wait of each checkout, which
SQLAlchemy does not report either: a data source whose waits are not ruled out is reported as undecided, with the
reason, and for the others the check states what was recorded, never that nobody waited.
The measurement and its limits are in ``insights/pool_demand.py``.
"""

from __future__ import annotations

from collections import Counter

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.pool_demand import Analysis, Held, Measurement, Owner, analyse
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, median, millis
from sharpit.engine.sqla.leases import PoolFacts, Pools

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
SUBJECT = "Connection pools of this process"
UNSEEN_WAIT = "A wait while connection attempts were failing is not seen."
LIMITATIONS: tuple[str, ...] = (
    "The number of timeouts is a minimum: one that the application handles without logging it is not recorded.",
    "A listed pool did not necessarily time out, and a pool that sharpit did not observe may have: one of an "
    "unregistered engine with no pool event since the capture began, or one of another process that passed its error "
    "on.",
    "The number of connections checked out at once is the most that sharpit saw, a lower bound: connections that were "
    "still being opened, and use before the capture began, may be missing from it.",
    UNSEEN_WAIT,
    "SQLAlchemy does not report how long a checkout waited, so the waits of the other checkouts are unknown and no "
    "larger pool is simulated.",
    "Counts only connections taken from this process's SQLAlchemy pools; direct driver connections, other processes "
    "and external poolers (such as PgBouncer) are outside visibility.",
)
MAX_ROUTES = 10
MAX_NAMED_ROUTES = 3
MAX_POOLS = 10


def _route(owner: Owner | Held) -> str:
    request = owner.request if isinstance(owner, Held) else owner[1]
    return request.route if request else UNATTRIBUTED


def _where(timeouts: tuple[Owner, ...]) -> str:
    routes = sorted(Counter(map(_route, timeouts)).items(), key=lambda item: (-item[1], item[0]))
    named = [f"{n} on `{route}`" if route != UNATTRIBUTED else f"{n} unattributed" for route, n in routes]
    if rest := sum(n for _, n in routes[MAX_NAMED_ROUTES:]):
        named[MAX_NAMED_ROUTES:] = [f"{rest} on other routes"]
    return ", ".join(named)


def _pool(facts: PoolFacts) -> str:
    name = "a pool of an engine that is not registered" if facts.data_source is None else f"`{facts.data_source}`"
    if facts.data_source is not None and not facts.current:
        name += ", a pool since replaced or discarded"
    if facts.maximum is None:
        return f"{name} ({'limit not known' if facts.may_have_waited else 'no pool limit'})"
    timeout = "no pool timeout" if facts.timeout_ms is None else f"pool timeout {facts.timeout_ms} ms"
    limit = counted(facts.maximum, "connection")
    return f"{name} (limited to {limit}, {timeout}, at least {facts.most} seen checked out at once)"


def _reached(facts: PoolFacts) -> bool:
    return facts.maximum is not None and facts.most >= facts.maximum


def _pools(pools: Pools) -> str:
    """Every known pool, by name: an order by how full each was seen would point at one."""
    known = sorted(pools.known, key=lambda f: (f.data_source is None, f.data_source or "", not f.current))
    if not known:
        return "The pools of this process are not known."
    shown, cut = known[:MAX_POOLS], known[MAX_POOLS:]
    head = "The one pool" if len(known) == 1 and not pools.left_out else counted(len(known), "pool")
    text = f"{head} observed in this process: {'; '.join(map(_pool, shown))}."
    if cut:
        at_limit = sum(map(_reached, cut))
        text += f" Left out of this list: {counted(len(cut), 'more pool')}, {at_limit} of them seen at the limit."
    if pools.left_out:
        text += " Some other pools that no longer exist are not in this list."
    return text


def _holds(analysis: Analysis) -> str:
    holds = {
        d.data_source: [h.ended_ns - h.obtained_ns for h in d.held if not (h.still_open or h.reserved)]
        for d, _ in analysis.demands
    }
    medians = [f"`{name}` {millis(median(held))} ms" for name, held in sorted(holds.items()) if held]
    if not medians:
        return ""
    more = f", {len(medians) - MAX_POOLS} more left out" if len(medians) > MAX_POOLS else ""
    return f" Median hold by data source name: {', '.join(medians[:MAX_POOLS])}{more}."


def _advice(m: Measurement) -> list[str]:
    """What the connections of one data source were held for: advice on its holds, not on a timeout."""
    advice: list[str] = []
    hold = m.hold
    if hold.non_sql_ns > hold.sql_ns:
        led_by = f"led by `{hold.top_non_sql_route}`; " if hold.top_non_sql_route else ""
        outbound = "including outbound remote/AI calls; " if hold.outbound_ns else ""
        advice.append(
            f"Connections of `{m.data_source}` spent {round(100 * hold.non_sql_ns / hold.total_ns)}% of their "
            f"SQL-qualified hold time outside SQL execution ({led_by}{outbound}check the Transactions panel to shorten "
            "lease time before growing the pool)."
        )
    if m.most_per_request >= 2:
        if m.nested_on_workers:
            risk = (
                f"deadlock unless `pool >= workers * ({m.most_per_request - 1}) + 1`, where workers is AnyIO's worker "
                "thread limit, 40 by default"
            )
        else:
            risk = (
                "deadlock; the number of asyncio tasks that can do so at once is not known, so no pool size is given "
                "that rules it out"
            )
        advice.append(
            f"At least one request held {m.most_per_request} connections of `{m.data_source}` simultaneously "
            "(`connections-per-request`); verify whether those checkouts were nested (which risks hold-and-wait "
            f"{risk}) or independent parallel work."
        )
    return advice


def _limitations(snapshot: Snapshot, measurements: list[Measurement], held: list[Held]) -> list[str]:
    limitations = list(LIMITATIONS)
    if any(facts.local for facts in snapshot.pools.known):
        limitations.append(
            "A database runs on this machine, so its recorded hold times include shared host CPU contention."
        )
    if any(m.hold.non_sql_ns > m.hold.sql_ns for m in measurements):
        limitations.append(
            "The advice on hold time is about the connections of the named data source and does not explain a timeout."
        )
        limitations.append(
            "Outbound HTTP calls are not recorded, so the hold time outside SQL does not say how much of it they took."
        )
    if errors := sum(m.connect_errors for m in measurements):
        limitations.append(f"Excluded {counted(errors, 'failed connect')} from the timeouts.")
    evicted, dropped = snapshot.status.get("evictedEvents", 0), snapshot.status.get("droppedEvents", 0)
    if evicted or dropped:
        limitations.append(
            f"The runtime journal evicted {evicted} events and dropped {dropped} at admission; reserved timeout events "
            "survive longer than routine checkouts."
        )
    if reserved := sum(lease.reserved for lease in held):
        limitations.append(
            f"Left out of the checkouts and the median holds: {counted(reserved, 'connection')} that the journal kept "
            f"only because {'it was' if reserved == 1 else 'they were'} held long."
        )
    if snapshot.open_connections.overflowed:
        limitations.append(
            "In-flight open-connection tracking reached its 4,096-lease cap; active concurrency is a lower bound."
        )
    if leaked := sum(m.leaked for m in measurements):
        limitations.append(
            f"{counted(leaked, 'borrowed connection')} {'was' if leaked == 1 else 'were'} garbage-collected "
            "without close()."
        )
    return limitations


def _rows(held: list[Held], timeouts: tuple[Owner, ...]) -> list[list[str]]:
    held = [lease for lease in held if not lease.reserved]
    checkouts, timed_out = Counter(map(_route, held)), Counter(map(_route, timeouts))
    holds: dict[str, list[int]] = {}
    for lease in held:
        if not lease.still_open:
            holds.setdefault(_route(lease), []).append(lease.ended_ns - lease.obtained_ns)
    ranked = sorted({*checkouts, *timed_out}, key=lambda route: (-timed_out[route], route))
    return [
        [
            route,
            str(checkouts[route]),
            str(timed_out[route]),
            millis(median(holds[route])) if route in holds else "—",
        ]
        for route in ranked[:MAX_ROUTES]
    ]


def _exemplars(held: list[Held], timeouts: tuple[Owner, ...]) -> list[str]:
    """At most two requests that timed out, then those that held a connection longest; three in all."""
    timed_out = list(dict.fromkeys(request.request_id for _, request in timeouts if request))[:2]
    longest = sorted((h for h in held if h.request), key=lambda h: h.obtained_ns - h.ended_ns)
    return list(dict.fromkeys([*timed_out, *(h.request.request_id for h in longest if h.request)]))[:3]


def _finding(snapshot: Snapshot, analysis: Analysis) -> Finding:
    timeouts = analysis.timeouts
    held = [lease for demand, _ in analysis.demands for lease in demand.held]
    measurements = [m for _, m in analysis.demands]
    timed_out = {request_id for request_id, _ in timeouts if request_id}
    asked = timed_out | {lease.request_id for lease in held if lease.request_id}
    total, old = counted(len(timeouts), "checkout"), analysis.reserved_timeouts
    if old:
        total += f" timed out ({old} of them kept by the journal only because {'it' if old == 1 else 'they'} failed)"
    else:
        total += " timed out"
    return Finding(
        key=SUBJECT,
        subject=SUBJECT,
        sufficient=True,
        sentence=(
            f"At least {total}: {_where(timeouts)}. SQLAlchemy does not report "
            f"which pool a timeout came from. {_pools(snapshot.pools)}{_holds(analysis)}"
        ),
        eligible=max(1, len(asked)),
        affected=max(1, len(timed_out)),
        what_to_check=[
            "Check which engine the routes that timed out use, and pass every engine to `install(engines=[...])` so "
            "that its pool has a name here.",
            "Verify whether this workload and concurrency match expected traffic, and check `DB-POOL-002` before "
            "raising `pool_size` or `max_overflow` against the database server's connection limit.",
            *[text for m in measurements for text in _advice(m)][:MAX_POOLS],
        ],
        exemplar_request_ids=_exemplars(held, timeouts),
        columns=COLUMNS,
        rows=_rows(held, timeouts),
        limitations=_limitations(snapshot, measurements, held),
    )


def _undecided(measurements: list[Measurement]) -> str:
    total = len(measurements)
    reasons = Counter(doubt for m in measurements for doubt in m.doubts)
    named = [reason if total == 1 else f"{reason} ({n} of {total})" for reason, n in reasons.items()]
    return (
        f"{counted(total, 'data source')} {'is' if total == 1 else 'are'} undecided: {'; '.join(named)}. SQLAlchemy "
        "does not report how long a checkout waited."
    )


def _uncounted(analysis: Analysis) -> str | None:
    undecided = [m for _, m in analysis.demands if m.doubts]
    parts: list[str] = []
    if clear := len(analysis.demands) - len(undecided):
        parts.append(
            f"For {counted(clear, 'data source')}, no checkout timeout was recorded, and no recorded checkout found "
            f"every connection in use. {UNSEEN_WAIT}"
        )
    if undecided:
        parts.append(_undecided(undecided))
    if analysis.unplaced:
        parts.append(f"{counted(analysis.unplaced, 'connection event')} had no data source name or checkout time.")
    return " ".join(parts) or None


def evaluate(snapshot: Snapshot) -> Evaluation:
    """BootUI counts every data source with a recorded connection or failed connect as work, an undecided one too."""
    analysis = analyse(snapshot)
    findings = [_finding(snapshot, analysis)] if analysis.timeouts else []
    return Evaluation(len(analysis.touched), findings, _uncounted(analysis), has_eligible_work=bool(analysis.demands))
