"""``connections-per-request``: BootUI ``E/insights/ConnectionsPerRequest.java:24-41`` (evaluation ``:44-99``,
``maxHeldTogether`` ``:101-132``). One request holding two or more connections of one data source at the same time,
such as a ``REQUIRES_NEW`` transaction inside another. Intervals come from each connection's monotonic checkout time
(``checkoutNanos``, ``perf_counter_ns`` at checkout) and hold duration, so sequential connections never count as held
together.

Deviations (proposed, by field):
- ``uncounted``: BootUI skips a connection with no data source name or no checkout time without a word. sharpit's
  producer writes ``dataSource`` null for an engine the registry does not hold, so the check counts those connections
  and says so: "nothing found" over connections it could not place is never a clean result.
- ``not_applicable``: http records exist but none names a request id (the exposure withheld them), so no connection can
  be placed in a request.
- ``shared pool``: SQLAlchemy's ``StaticPool`` and ``SingletonThreadPool`` (in-memory sqlite) hand the same
  connection to a checkout made while another is held (``SingletonThreadPool``: on one thread), so a nested checkout
  is one event and cannot overlap anything; the check says so in its reason.
- the pool size is a queue pool's size plus its overflow (``DataSourcePoolSizes`` reads Hikari's maximum); another pool
  or an unbounded overflow has none, and the pool maximum is then reported as unavailable.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, stable_hash

KIND = "connections-per-request"
TITLE = "Connections held together"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"connection"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

COLUMNS = ["Request", "Connections held together"]


def not_applicable(snapshot: Snapshot) -> str | None:
    """http records exist but none names a request id: the exposure withheld them, so no connection can be placed."""
    return ids_withheld(snapshot, "connections cannot be placed in a request")


def _span(event: dict[str, object]) -> tuple[str, int, int] | None:
    """``(data source, checkout, release)`` of a connection event, or ``None`` if it has no name or checkout time."""
    data_source, checkout, held = event.get("dataSource"), event.get("checkoutNanos"), event.get("durationNanos")
    if not isinstance(data_source, str) or not data_source:
        return None
    if not isinstance(checkout, int) or isinstance(checkout, bool) or checkout < 0:
        return None
    hold = held if isinstance(held, int) and not isinstance(held, bool) else 0
    return data_source, checkout, checkout + max(0, hold)


def _most_at_once(spans: list[tuple[int, int]]) -> int:
    """The most spans open at once; at equal instants a release comes before a checkout (``maxHeldTogether``)."""
    edges = sorted([(start, 1) for start, _ in spans] + [(end, -1) for _, end in spans])
    open_now = most = 0
    for _, step in edges:
        open_now += step
        most = max(most, open_now)
    return most


def max_held_together(request: Request) -> tuple[dict[str, int], int]:
    """The most connections of each data source the request held at once, and how many it could not place."""
    spans: dict[str, list[tuple[int, int]]] = {}
    unplaced = 0
    for event in request.children.get("connection", []):
        if event.get("failed"):  # a failed checkout held no connection
            continue
        span = _span(event)
        if span is None:
            unplaced += 1
        else:
            spans.setdefault(span[0], []).append((span[1], span[2]))
    return {data_source: _most_at_once(held) for data_source, held in spans.items()}, unplaced


def _finding(
    route: str, data_source: str, rows: list[tuple[str, int]], eligible: int, held: int, pool: int | None
) -> Finding:
    rows = sorted(rows, key=lambda row: -row[1])  # stable: requests of equal count keep their order
    pool_check = (
        "Check the pool's maximum size"
        if pool is None
        else f"Compare the pool's current maximum of {counted(pool, 'connection')}"
    )
    return Finding(
        key=f"{route}:{stable_hash(data_source)}", subject=route, sufficient=True,
        sentence=f"`{route}` held {held} connections of `{data_source}` at the same time in {len(rows)} of "
        f"{counted(eligible, 'request')}.",
        eligible=eligible, affected=len(rows),
        what_to_check=[
            "Check whether these checkouts were nested, such as REQUIRES_NEW inside an open transaction, or parallel "
            "independent work (Transactions).",
            f"{pool_check} against the work that uses it. If checkouts are nested, could a request need another "
            "connection while holding one (Database Connection Pools)?",
        ],
        exemplar_request_ids=[request_id for request_id, _ in rows[:3]], columns=COLUMNS,
        rows=[[request_id, str(count)] for request_id, count in rows],
        limitations=[
            "Counts logical connections the application obtained, not physical connections. Overlap does not establish "
            "waiting or deadlock.",
            "Captured checkout thread names and execution ids do not establish serial ownership or nesting, so no "
            "hold-and-wait concurrency estimate is inferred.",
            "The pool's maximum size is unavailable."
            if pool is None
            else "The current pool maximum may differ from when these connections were recorded.",
        ],
    )  # fmt: skip


def _route_findings(snapshot: Snapshot, route: str, requests: list[Request]) -> tuple[list[Finding], int, int]:
    by_data_source: dict[str, list[tuple[str, int]]] = {}
    eligible_by_data_source: dict[str, int] = {}
    eligible = 0
    unplaced = 0
    for request in requests:
        most, skipped = max_held_together(request)
        unplaced += skipped
        if most:
            eligible += 1
        for data_source, held in most.items():
            eligible_by_data_source[data_source] = eligible_by_data_source.get(data_source, 0) + 1
            if held >= 2:
                by_data_source.setdefault(data_source, []).append((request.request_id, held))
    findings = [
        _finding(
            route,
            data_source,
            rows,
            eligible_by_data_source[data_source],
            max(held for _, held in rows),
            snapshot.pool_size(data_source),
        )
        for data_source, rows in by_data_source.items()
    ]
    return findings, eligible, unplaced


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "connection"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    unplaced = 0
    for route, requests in by_route.items():
        route_findings, route_eligible, skipped = _route_findings(snapshot, route, requests)
        findings += route_findings
        eligible += route_eligible
        unplaced += skipped
    uncounted = len(snapshot.requests) - eligible
    notes = [*_uncounted_note(uncounted), *_unplaced_note(unplaced), *_shared_pool_notes(snapshot)]
    return Evaluation(eligible, findings, " ".join(notes) or None)


def _uncounted_note(uncounted: int) -> list[str]:
    if not uncounted:
        return []
    return [
        f"{uncounted} requests or executions had no observed logical connection; SQL execution capture alone does "
        "not establish connection absence."
    ]


def _unplaced_note(unplaced: int) -> list[str]:
    if not unplaced:
        return []
    return [
        f"{counted(unplaced, 'connection')} had no data source name or checkout time, so "
        f"{'it is' if unplaced == 1 else 'they are'} not counted as held together."
    ]


def _shared_pool_notes(snapshot: Snapshot) -> list[str]:
    """A pool that hands one connection to every checkout journals a nested checkout as one event, so nothing it
    holds can be told apart as held together: say so rather than read it as "none held together"."""
    names = dict.fromkeys(
        name for event in snapshot.records.get("connection", ()) if isinstance(name := event.get("dataSource"), str)
    )
    return [
        f"The pool of `{name}` ({pool}) hands the same connection to a checkout made while another is held, so a "
        "connection held inside another is journaled once and cannot be counted as held together."
        for name in names
        if (pool := snapshot.shared_pool(name))
    ]
