"""``slow-flush``: BootUI ``E/insights/SlowFlush.java``.

A route whose requests spent 100 ms or more in ORM flushes (full, automatic, and unknown-origin together) and at least
a fifth of their ORM time, in three requests or more. Requests with incomplete ORM timings are never turned into zero:
they are left out of the judged count and reported as uncounted.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import OrmTotals, no_orm_sessions
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis, unit

KIND = "slow-flush"
TITLE = "Slow ORM flushes"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_FLUSH_NANOS = 100_000_000  # 100 ms
MIN_SHARE_DENOMINATOR = 5  # 1/5 == 20 %
MIN_REQUESTS = 3

COLUMNS = ["Request", "Flush time (ms)", "Of which auto-flushes (ms)", "Most entities in a session"]
CHECKS = [
    "If the ORM session holds many entities (see `large-persistence-context`), select only the needed columns instead "
    "of ORM entities, stream rows with `execution_options(yield_per=...)`, or flush and clear between chunks "
    "(`session.expunge_all()`).",
    "For bulk writes, use `insert(Model).values([...])` instead of adding each ORM instance, and omit "
    "`session.commit()` for read-only work so dirty checking does not run.",
    "If the time is in auto-flushes, run queries before modifying entities, or wrap read queries that do not need "
    "pending changes in `with session.no_autoflush:`; `orm-auto-flush` reports auto-flushes that wrote.",
]
BASE_LIMITATIONS: tuple[str, ...] = (
    "The flush timeline keeps only the first 16 flushes of a session; totals still include all.",
    "Flush time is the time in SQLAlchemy's flush callbacks, full flushes and auto-flushes together, without the "
    "statements the journal recorded; ORM time is that plus the statements' time.",
    "Time waiting for a pooled connection or preparing a statement inside a flush counts as flush time, and the "
    "entity count is the most any session of the request held.",
)


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "ORM flushes cannot be placed in a request") or no_orm_sessions(snapshot)


def _is_slow(totals: OrmTotals) -> bool:
    flush = totals.total_flush_nanos
    orm_ns = totals.orm_nanos
    return (
        flush is not None
        and orm_ns is not None
        and flush >= MIN_FLUSH_NANOS
        and flush * MIN_SHARE_DENOMINATOR >= orm_ns
    )


def _auto_flush_cell(totals: OrmTotals) -> str:
    if totals.unknown_flushes > 0 or totals.auto_flush_nanos is None:
        return "unknown"
    return millis(totals.auto_flush_nanos)


def _uncounted_note(count: int, noun: str) -> str:
    verb = "is" if count == 1 else "are"
    return f"{counted(count, noun)} had incomplete ORM statement or flush timings and {verb} not counted."


def _limitations(slow: list[OrmTotals], route_incomplete: int, noun: str) -> list[str]:
    notes: list[str] = list(BASE_LIMITATIONS)
    if any(t.entities_lower_bound for t in slow):
        notes.append(
            "SQLAlchemy's identity map holds entities weakly, so the entity count at a flush or commit is a lower "
            "bound (at least N)."
        )
    if any(t.unknown_flushes > 0 for t in slow):
        notes.append(
            "Some flushes had an unrecognized caller; their time counts toward total flush time, while the "
            "auto-flush share is shown as unknown."
        )
    if route_incomplete > 0:
        notes.append(_uncounted_note(route_incomplete, noun))
    return notes


def _finding(route: str, slow: list[OrmTotals], with_orm: int, route_incomplete: int) -> Finding:
    slow.sort(key=lambda t: -(t.total_flush_nanos or 0))
    noun = unit(route)
    top_flush = slow[0].total_flush_nanos or 0
    return Finding(
        key=route,
        subject=route,
        sufficient=True,
        sentence=(
            f"`{route}` spent up to {millis(top_flush)} ms flushing its ORM session in one {noun}, in {len(slow)} of "
            f"{counted(with_orm, noun)}. Those {len(slow)} took at least 100 ms and a fifth of their ORM time each."
        ),
        eligible=with_orm,
        affected=len(slow),
        what_to_check=list(CHECKS),
        exemplar_request_ids=[t.request_id for t in slow[:3]],
        columns=list(COLUMNS),
        rows=[[t.request_id, millis(t.total_flush_nanos or 0), _auto_flush_cell(t), t.entity_cell()] for t in slow],
        limitations=_limitations(slow, route_incomplete, noun),
    )


def _evaluate_route(route: str, requests: list[Request]) -> tuple[Finding | None, int, int]:
    slow: list[OrmTotals] = []
    with_orm = 0
    incomplete = 0
    for request in requests:
        totals = OrmTotals.of(request)
        if totals is None:
            continue
        if totals.total_flush_nanos is None or totals.orm_nanos is None:
            incomplete += 1
            continue
        with_orm += 1
        if _is_slow(totals):
            slow.append(totals)
    finding = _finding(route, slow, with_orm, incomplete) if len(slow) >= MIN_REQUESTS else None
    return finding, with_orm, incomplete


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "orm"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    unjudged = 0
    for route, requests in by_route.items():
        finding, route_eligible, route_incomplete = _evaluate_route(route, requests)
        eligible += route_eligible
        unjudged += route_incomplete
        if finding is not None:
            findings.append(finding)
    uncounted = _uncounted_note(unjudged, "request") if unjudged > 0 else None
    return Evaluation(eligible, findings, uncounted)
