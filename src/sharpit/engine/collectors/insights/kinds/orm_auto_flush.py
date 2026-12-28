"""``orm-auto-flush``: BootUI ``E/insights/OrmAutoFlush.java``.

SQLAlchemy writing pending changes before queries of one request, three times or more, or for at least a fifth of the
request's ORM time. Requests with incomplete ORM timings or flushes of unknown origin are never treated as zero
auto-flushes: they are left out of the judged count and reported as uncounted.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import OrmTotals, no_orm_sessions
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis, unit

KIND = "orm-auto-flush"
TITLE = "ORM auto-flushes"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_AUTO_FLUSHES = 3
MIN_SHARE_DENOMINATOR = 5  # 1/5 == 20 %
PROMINENT_AUTO_FLUSH_NANOS = 2_000_000  # 2 ms

COLUMNS = ["Request", "Auto-flushes that wrote", "Auto-flushing (ms)", "ORM time (ms)"]
CHECKS = [
    "Run the queries before modifying entities, or move the writes after the reads.",
    "If a query does not need pending changes, wrap it in `with session.no_autoflush:` (or configure "
    "`sessionmaker(autoflush=False)` and call `session.flush()` explicitly).",
]
BASE_LIMITATIONS: tuple[str, ...] = (
    "Counts auto-flushes that executed a statement; checks that found nothing to write add time only (SQLAlchemy "
    "skips the flush callback when nothing is pending).",
    "ORM time is the session's flush time plus the statements it executed.",
)


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "ORM auto-flushes cannot be placed in a request") or no_orm_sessions(snapshot)


def _is_flagged(totals: OrmTotals) -> bool:
    auto = totals.auto_flushes
    auto_ns = totals.auto_flush_nanos
    orm_ns = totals.orm_nanos
    if auto is None or auto <= 0 or auto_ns is None or orm_ns is None:
        return False
    return auto >= MIN_AUTO_FLUSHES or auto_ns * MIN_SHARE_DENOMINATOR >= orm_ns


def _uncounted_notes(incomplete: int, unknown_origin: int, noun: str) -> list[str]:
    notes: list[str] = []
    if incomplete > 0:
        verb = "is" if incomplete == 1 else "are"
        notes.append(
            f"{counted(incomplete, noun)} had incomplete ORM statement or flush timings and {verb} not counted."
        )
    if unknown_origin > 0:
        verb = "is" if unknown_origin == 1 else "are"
        notes.append(
            f"{counted(unknown_origin, noun)} had flushes of unknown origin, so auto-flushes could not be judged and "
            f"{verb} not counted."
        )
    return notes


def _finding(route: str, flagged: list[OrmTotals], with_orm: int, route_incomplete: int, route_unknown: int) -> Finding:
    flagged.sort(key=lambda t: -(t.auto_flushes or 0))
    most = flagged[0].auto_flushes or 0
    max_auto_ns = max((t.auto_flush_nanos or 0) for t in flagged)
    prominent = most >= MIN_AUTO_FLUSHES or max_auto_ns >= PROMINENT_AUTO_FLUSH_NANOS
    noun = unit(route)
    times = "time" if most == 1 else "times"
    return Finding(
        key=route,
        subject=route,
        sufficient=True,
        sentence=(
            f"`{route}` made the ORM write pending changes before a query up to {most} {times} in one {noun}, in "
            f"{len(flagged)} of {counted(with_orm, noun)}."
        ),
        eligible=with_orm,
        affected=len(flagged),
        what_to_check=list(CHECKS),
        exemplar_request_ids=[t.request_id for t in flagged[:3]],
        columns=list(COLUMNS),
        rows=[
            [t.request_id, str(t.auto_flushes or 0), millis(t.auto_flush_nanos or 0), millis(t.orm_nanos or 0)]
            for t in flagged
        ],
        limitations=[*BASE_LIMITATIONS, *_uncounted_notes(route_incomplete, route_unknown, noun)],
        unlisted=None if prominent else listing.ON_REQUEST,
    )


def _evaluate_route(route: str, requests: list[Request]) -> tuple[Finding | None, int, int, int]:
    flagged: list[OrmTotals] = []
    with_orm = 0
    incomplete = 0
    unknown_origin = 0
    for request in requests:
        totals = OrmTotals.of(request)
        if totals is None:
            continue
        if (
            totals.incomplete
            or totals.auto_flushes is None
            or totals.auto_flush_nanos is None
            or totals.orm_nanos is None
        ):
            incomplete += 1
            continue
        if totals.unknown_flushes > 0:
            unknown_origin += 1
            continue
        with_orm += 1
        if _is_flagged(totals):
            flagged.append(totals)
    finding = _finding(route, flagged, with_orm, incomplete, unknown_origin) if flagged else None
    return finding, with_orm, incomplete, unknown_origin


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "orm"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    unjudged_incomplete = 0
    unjudged_unknown = 0
    for route, requests in by_route.items():
        finding, route_eligible, route_incomplete, route_unknown = _evaluate_route(route, requests)
        eligible += route_eligible
        unjudged_incomplete += route_incomplete
        unjudged_unknown += route_unknown
        if finding is not None:
            findings.append(finding)
    uncounted = " ".join(_uncounted_notes(unjudged_incomplete, unjudged_unknown, "request")) or None
    return Evaluation(eligible, findings, uncounted)
