"""``connection-reacquisition``: BootUI ``E/insights/ConnectionReacquisition.java``.

One ORM session borrowing a DBAPI connection from the same engine two times or more, one after the other, in at least
three requests of a route. Two engines bound to one session (``Session(binds=...)``) are counted per pool via
``maxPoolAcquisitions`` and are not treated as a re-acquisition.

Deviations from BootUI:
- ``acquisitionNanos`` is null for SQLAlchemy events (never turned into zero: shown as ``unknown`` in the evidence
  table). Two borrows across an outbound AI or REST call are exempted when acquisition time is under 5 ms or unknown.
- Prominence uses BootUI's 3-acquisition or 5 ms bar (without promoting 2-borrow routes merely because a call site was
  placed after commit), so FastAPI's ``commit()`` then ``refresh(obj)`` pattern stays unlisted by default.
- FastAPI has no Open-Session-In-View phase, so the ``lazy-sql-after-handler`` limitation is omitted.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import no_orm_sessions
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis, unit
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows

KIND = "connection-reacquisition"
TITLE = "Connections re-acquired in a session"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm"})
OPTIONAL_READS: frozenset[str] = frozenset({"sql", "transaction"})
IMPLEMENTED = True

MIN_ACQUISITIONS = 2
MIN_REQUESTS = 3
MAX_CALL_SITES = 3
PROMINENT_ACQUISITIONS = 3
PROMINENT_ACQUISITION_NANOS = 5_000_000  # 5 ms
_ASYNC_EXECUTION_PREFIX = "async-"  # BootUI ExecutionIds.ASYNC_PREFIX

BASE_COLUMNS: tuple[str, ...] = ("Request", "Acquisitions", "Acquisition time (ms)", "Session SQL")
CALL_SITES_COLUMN = "Call sites after the first transaction"
REFRESH_CHECK = (
    "If a POST calls `session.commit()` and then `session.refresh(obj)`, call `session.flush()`, "
    "`session.refresh(obj)`, then `session.commit()` (or configure `sessionmaker(expire_on_commit=False)`) "
    "so both stay in one transaction."
)
BASE_LIMITATIONS: tuple[str, ...] = (
    "Counts SQLAlchemy's session connection acquisitions per engine, not the pool's total borrow count or how long "
    "a connection was held.",
    "Two engines bound to one session (`binds`) are counted per engine, so one transaction touching two engines "
    "is not reported as a re-acquisition.",
)


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "ORM connection acquisitions cannot be placed in a request") or no_orm_sessions(
        snapshot
    )


@dataclass
class _Reacquired:
    request_id: str
    acquisitions: int
    acquisition_nanos: int | None
    statements: int | None
    call_sites: list[str] = field(default_factory=list[str])
    placed: bool = False


def _session_acquisitions(event: dict[str, object]) -> int | None:
    if event.get("statementsIncomplete") is True:
        return None
    raw = event.get("maxPoolAcquisitions") if "maxPoolAcquisitions" in event else event.get("connectionAcquisitions")
    value = count(raw)
    return value if value is not None and value >= 0 else None


def _session_acq_nanos(event: dict[str, object]) -> int | None:
    value = count(event.get("acquisitionNanos"))
    return value if value is not None and value >= 0 else None


def _session_statements(event: dict[str, object]) -> int | None:
    value = count(event.get("statements"))
    return value if value is not None and value >= 0 else None


def _is_async_execution(event: dict[str, object]) -> bool:
    execution_id = event.get("executionId")
    return isinstance(execution_id, str) and execution_id.startswith(_ASYNC_EXECUTION_PREFIX)


def _place_call_sites(request: Request, thread: str | None, result: _Reacquired) -> None:
    windows = TransactionWindows(request.children["transaction"])
    first = windows.first(thread)
    if first is None or not windows.complete:
        return
    sites: list[str] = []
    seen: set[str] = set()
    for event in request.children["sql"]:
        if event.get("provenance") != "EXECUTION" or _is_async_execution(event):
            continue
        if not windows.can_place(event):
            return
        completed = count(event.get("completedNanos"))
        if completed is not None and completed > first.end_nanos:
            site = text_or_none(event.get("callSite"))
            if site is not None and site not in seen:
                seen.add(site)
                sites.append(site)
    result.placed = True
    result.call_sites.extend(sites[:MAX_CALL_SITES])


def _worst_session(request: Request, placeable: bool) -> tuple[_Reacquired | None, bool]:
    """Return ``(worst_session, incomplete)`` for ``request``; incomplete sessions are never read as zero."""
    events = request.children.get("orm", ())
    if not events:
        return None, False
    best: _Reacquired | None = None
    best_thread: str | None = None
    for event in events:
        acquisitions = _session_acquisitions(event)
        if acquisitions is None:
            return None, True
        acq_nanos = _session_acq_nanos(event)
        candidate = _Reacquired(request.request_id, acquisitions, acq_nanos, _session_statements(event))
        if best is None or (candidate.acquisitions, candidate.acquisition_nanos or -1) > (
            best.acquisitions,
            best.acquisition_nanos or -1,
        ):
            best = candidate
            best_thread = text_or_none(event.get("thread"))
    if best is not None and placeable and best.acquisitions >= MIN_ACQUISITIONS:
        _place_call_sites(request, best_thread, best)
    return best, False


def _outbound_complete(snapshot: Snapshot) -> bool:
    return (
        snapshot.available("rest-client")
        and snapshot.dropped("rest-client") == 0
        and (not snapshot.journaled("ai") or (snapshot.available("ai") and snapshot.dropped("ai") == 0))
    )


def _lead_check(any_external_call: bool, outbound_complete: bool) -> str:
    if any_external_call:
        return (
            "Group adjacent database work before or after outbound HTTP or AI calls; do not wrap external calls "
            "in a single transaction, which holds a database connection across network I/O."
        )
    if not outbound_complete:
        return (
            "Group reads in one transaction (or fetch what the handler needs upfront) only after verifying no "
            "outbound HTTP or AI call runs between the borrows."
        )
    return (
        "Run the reads in one transaction (or fetch what the response needs in the handler); reads outside a "
        "transaction re-borrow a connection each time."
    )


def _uncounted_note(incomplete: int, noun: str) -> str:
    verb = "is" if incomplete == 1 else "are"
    return f"{counted(incomplete, noun)} had incomplete ORM session records and {verb} not counted."


def _limitations(
    reacquired: list[_Reacquired],
    placeable: bool,
    sites: bool,
    unplaced: int,
    route_incomplete: int,
    noun: str,
) -> list[str]:
    notes: list[str] = list(BASE_LIMITATIONS)
    if any(r.acquisition_nanos is None for r in reacquired):
        notes.append(
            "Connection acquisition time is not measured (SQLAlchemy reports no start of an acquisition), so it is "
            "shown as unknown."
        )
    if not placeable:
        notes.append(
            "Call sites are omitted: they need recorded SQL and transactions, and this run's transaction or SQL "
            "evidence is missing or incomplete."
        )
    elif unplaced > 0:
        notes.append(
            f"Call sites are omitted for {counted(unplaced, noun)} whose statements could not be placed against a "
            "transaction: none was recorded, or a transaction or statement had no monotonic time."
        )
    if sites:
        notes.append(
            f"Call sites are the statements the {noun} ran after its first transaction ended, up to "
            f"{MAX_CALL_SITES} for each, whichever ORM session or DBAPI client issued them."
        )
    if route_incomplete > 0:
        notes.append(_uncounted_note(route_incomplete, noun))
    return notes


def _rows(reacquired: list[_Reacquired], sites: bool) -> list[list[str]]:
    out: list[list[str]] = []
    for r in reacquired:
        acq_cell = "unknown" if r.acquisition_nanos is None else millis(r.acquisition_nanos)
        stmt_cell = "unknown" if r.statements is None else str(r.statements)
        row = [r.request_id, str(r.acquisitions), acq_cell, stmt_cell]
        if sites:
            row.append("not placed" if not r.placed else (", ".join(r.call_sites) if r.call_sites else "-"))
        out.append(row)
    return out


def _finding(
    snapshot: Snapshot,
    route: str,
    reacquired: list[_Reacquired],
    measured: int,
    placeable: bool,
    any_external_call: bool,
    route_incomplete: int,
) -> Finding:
    reacquired.sort(key=lambda r: (-r.acquisitions, -(r.acquisition_nanos or -1)))
    noun = unit(route)
    sufficient = len(reacquired) >= MIN_REQUESTS
    sites = any(r.call_sites for r in reacquired)
    unplaced = sum(1 for r in reacquired if not r.placed)
    columns = [*BASE_COLUMNS, CALL_SITES_COLUMN] if sites else list(BASE_COLUMNS)
    most = reacquired[0].acquisitions
    known_acq = [r.acquisition_nanos for r in reacquired if r.acquisition_nanos is not None]
    max_acq = max(known_acq, default=None)
    prominent = sufficient and (
        most >= PROMINENT_ACQUISITIONS or (max_acq is not None and max_acq >= PROMINENT_ACQUISITION_NANOS)
    )
    tail = (
        ""
        if sufficient
        else f" {MIN_REQUESTS} {noun}s with {MIN_ACQUISITIONS} acquisitions or more are needed to call it a pattern."
    )
    return Finding(
        key=route,
        subject=route,
        sufficient=sufficient,
        sentence=(
            f"`{route}` borrowed a DBAPI connection up to {most} times in one ORM session, in {len(reacquired)} of "
            f"{counted(measured, noun)}.{tail}"
        ),
        eligible=measured,
        affected=len(reacquired),
        what_to_check=[_lead_check(any_external_call, _outbound_complete(snapshot)), REFRESH_CHECK],
        exemplar_request_ids=[r.request_id for r in reacquired[:3]],
        columns=columns,
        rows=_rows(reacquired, sites),
        limitations=_limitations(reacquired, placeable, sites, unplaced, route_incomplete, noun),
        unlisted=None if prominent else listing.ON_REQUEST,
    )


def _evaluate_route(
    snapshot: Snapshot, route: str, requests: list[Request], placeable: bool
) -> tuple[Finding | None, int, int]:
    reacquired: list[_Reacquired] = []
    measured = 0
    incomplete = 0
    any_external_call = False
    for request in requests:
        worst, is_incomplete = _worst_session(request, placeable)
        if is_incomplete:
            incomplete += 1
            continue
        if worst is None:
            continue
        measured += 1
        if worst.acquisitions < MIN_ACQUISITIONS:
            continue
        external_call = bool(request.children["rest-client"] or request.children["ai"])
        if (
            external_call
            and worst.acquisitions == MIN_ACQUISITIONS
            and (worst.acquisition_nanos is None or worst.acquisition_nanos < PROMINENT_ACQUISITION_NANOS)
        ):
            continue
        any_external_call = any_external_call or external_call
        reacquired.append(worst)
    finding = (
        _finding(snapshot, route, reacquired, measured, placeable, any_external_call, incomplete)
        if reacquired
        else None
    )
    return finding, measured, incomplete


def evaluate(snapshot: Snapshot) -> Evaluation:
    placeable = (
        snapshot.available("sql")
        and snapshot.available("transaction")
        and snapshot.dropped("sql") == 0
        and snapshot.dropped("transaction") == 0
    )
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "orm", "sql", "transaction", "rest-client", "ai"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    unjudged = 0
    for route, requests in by_route.items():
        finding, measured, route_incomplete = _evaluate_route(snapshot, route, requests, placeable)
        eligible += measured
        unjudged += route_incomplete
        if finding is not None:
            findings.append(finding)
    uncounted = _uncounted_note(unjudged, "request") if unjudged > 0 else None
    return Evaluation(eligible, findings, uncounted)
