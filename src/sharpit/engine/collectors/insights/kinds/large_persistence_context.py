"""``large-persistence-context``: BootUI ``E/insights/LargePersistenceContext.java``.

A route whose ORM sessions held 500 entities or more at a flush or commit in three requests or more. SQLAlchemy's
identity map holds entities weakly, so a sampled size is a lower bound (shown as ``at least N``, never ``up to N``).
"At least N in K requests" is said with the smallest N of those requests, so it holds for each; the largest is named
beside it.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import OrmTotals, left_uncounted, no_orm_sessions
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, requests_by_route
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import EXPUNGE_ALL_LOSES, counted, millis, unit

KIND = "large-persistence-context"
TITLE = "Large ORM sessions"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_ENTITIES = 500
MIN_REQUESTS = 3
PROMINENT_INSUFFICIENT_FLUSH_NANOS = 5_000_000  # 5 ms
UNSIZED = "an ORM session of unknown size, since it never flushed or committed,"

COLUMNS = ["Request", "Entities at a flush", "Flush time (ms)"]
CHECKS = [
    "Load only what the response needs: select specific columns instead of ORM entities, or stream rows with "
    "`execution_options(yield_per=...)`.",
    "For batch work, use `session.execute(insert(Model), rows)`, or flush and clear the session between chunks "
    f"with `session.expunge_all()`. {EXPUNGE_ALL_LOSES}",
]
BASE_LIMITATION = (
    "Counts entities in the identity map at a flush or commit; a read-only session that never flushes or commits is "
    "not measured."
)


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "ORM sessions cannot be placed in a request") or no_orm_sessions(snapshot)


def _limitations(any_lower_bound: bool, any_unknown_flush: bool) -> list[str]:
    notes = [BASE_LIMITATION]
    if any_lower_bound:
        notes.append(
            "SQLAlchemy's identity map holds entities weakly, so the count is a lower bound (at least N); a session "
            "that held more entities before they were collected may be under-counted or missed."
        )
    if any_unknown_flush:
        notes.append("Some requests had incomplete ORM flush timings, shown as unknown.")
    return notes


def _finding(route: str, large: list[OrmTotals], measured: int) -> Finding:
    large.sort(key=lambda t: -(t.entities or 0))
    noun = unit(route)
    sufficient = len(large) >= MIN_REQUESTS
    known_flushes = [t.total_flush_nanos for t in large if t.total_flush_nanos is not None]
    max_flush_ns = max(known_flushes, default=None)
    prominent = sufficient or (max_flush_ns is not None and max_flush_ns >= PROMINENT_INSUFFICIENT_FLUSH_NANOS)
    any_lower_bound = any(t.entities_lower_bound for t in large)
    any_unknown_flush = any(t.total_flush_nanos is None for t in large)
    peak, least = large[0].entities, large[-1].entities
    held = f"at least {least}" if any_lower_bound else f"up to {peak}"
    largest = f"; the largest held at least {peak}" if any_lower_bound and peak != least else ""
    tail = (
        ""
        if sufficient
        else f" {MIN_REQUESTS} {noun}s with {MIN_ENTITIES} entities or more are needed to call it a pattern."
    )
    return Finding(
        key=route,
        subject=route,
        sufficient=sufficient,
        sentence=(
            f"`{route}` held {held} entities in its ORM session in "
            f"{len(large)} of {counted(measured, noun)}{largest}.{tail}"
        ),
        eligible=measured,
        affected=len(large),
        what_to_check=list(CHECKS),
        exemplar_request_ids=[t.request_id for t in large[:3]],
        columns=list(COLUMNS),
        rows=[
            [t.request_id, t.entity_cell(), "unknown" if t.total_flush_nanos is None else millis(t.total_flush_nanos)]
            for t in large
        ],
        limitations=_limitations(any_lower_bound, any_unknown_flush),
        unlisted=None if prominent else listing.ON_REQUEST,
    )


def _evaluate_route(snapshot: Snapshot, route: str, requests: list[Request]) -> tuple[Finding | None, int, int]:
    """The finding, how many requests were measured, and how many were not: any session of unknown size can have been
    the large one, unless another one was."""
    large: list[OrmTotals] = []
    measured = unsized = 0
    for request in requests:
        if (totals := snapshot.orm_totals.get(request.request_id)) is None:
            continue
        if (totals.entities or 0) >= MIN_ENTITIES:
            large.append(totals)
        elif totals.unsized_sessions > 0:
            unsized += 1
            continue
        measured += 1
    return (_finding(route, large, measured) if large else None), measured, unsized


def evaluate(snapshot: Snapshot) -> Evaluation:
    findings: list[Finding] = []
    eligible = unsized = 0
    for route, requests in requests_by_route(snapshot).items():
        finding, measured, route_unsized = _evaluate_route(snapshot, route, requests)
        eligible += measured
        unsized += route_unsized
        if finding is not None:
            findings.append(finding)
    return Evaluation(eligible, findings, left_uncounted(unsized, "request", UNSIZED) if unsized > 0 else None)
