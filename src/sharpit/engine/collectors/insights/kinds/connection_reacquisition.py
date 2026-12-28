"""``connection-reacquisition``: BootUI ``E/insights/ConnectionReacquisition.java``.

One ORM session borrowing a DBAPI connection from the same engine two times or more, one after the other, in at least
three requests of a route. Two engines bound to one session (``Session(binds=...)``) are counted per pool via
``maxPoolAcquisitions`` and are not treated as a re-acquisition.

Deviations from BootUI:
- ``acquisitionNanos`` is null for SQLAlchemy events (never turned into zero: shown as ``unknown`` in the evidence
  table). BootUI leaves out two borrows around an outbound call when they took under 5 ms; an unknown time is not proof
  of that, so such requests are reported, with advice that keeps the call outside a transaction.
- Prominence uses BootUI's 3-acquisition or 5 ms bar (without promoting 2-borrow routes merely because a call site was
  placed after commit), so FastAPI's ``commit()`` then ``refresh(obj)`` pattern stays unlisted by default.
- FastAPI has no Open-Session-In-View phase, so the ``lazy-sql-after-handler`` limitation is omitted, and so is the
  advice for a view that loads lazily. The advice for one transaction says when SQLAlchemy borrows again: a read begins
  a transaction of its own there, where BootUI names reads outside one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sharpit.engine.capture import outbound
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import known, left_uncounted, no_orm_sessions
from sharpit.engine.collectors.insights.requests import (
    Request,
    count,
    events_by_request,
    ids_withheld,
    requests_by_route,
    text_or_none,
)
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis, unit
from sharpit.engine.collectors.insights.transaction_windows import NO_TRANSACTIONS, TransactionWindows

KIND = "connection-reacquisition"
TITLE = "Connections re-acquired in a session"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm"})
OPTIONAL_READS: frozenset[str] = frozenset({"sql", "transaction"})
READS_WHEN_DROPPED: frozenset[str] = frozenset({"ai", outbound.SOURCE})  # BootUI ``optionalReads(snapshot)``
IMPLEMENTED = True

MIN_ACQUISITIONS = 2
MIN_REQUESTS = 3
MAX_CALL_SITES = 3
PROMINENT_ACQUISITIONS = 3
PROMINENT_ACQUISITION_NANOS = 5_000_000  # 5 ms
_ASYNC_EXECUTION_PREFIX = "async-"  # BootUI ExecutionIds.ASYNC_PREFIX

INCOMPLETE = "incomplete ORM session records"
BASE_COLUMNS: tuple[str, ...] = ("Request", "Acquisitions", "Acquisition time (ms)", "Session SQL")
CALL_SITES_COLUMN = "Call sites after the first transaction"
REFRESH_CHECK = (
    "If the route uses an object after `session.commit()`, do both: call `session.flush()`, `session.refresh(obj)`, "
    "then `session.commit()`, with no refresh after it, and create the session with `expire_on_commit=False`. Either "
    "one alone still borrows again: a refresh after the commit does, and so does reading an object that the "
    "commit expired. Also load each relationship that the response reads before the commit, for example with "
    '`session.refresh(obj, ["name"])`: the first read of one after it borrows again. The object then keeps its values '
    "from before the commit and can be stale: read it again where a change by another transaction matters."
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


type _Events = list[dict[str, object]]  # of one request and one source


@dataclass
class _Reacquired:
    request_id: str
    acquisitions: int
    acquisition_nanos: int | None
    statements: int | None
    call_sites: list[str] = field(default_factory=list[str])
    placed: bool = False

    @property
    def is_cheap(self) -> bool:
        return self.acquisition_nanos is not None and self.acquisition_nanos < PROMINENT_ACQUISITION_NANOS


def _session_acquisitions(event: dict[str, object]) -> int | None:
    if event.get("statementsIncomplete") is True:
        return None
    return known(event, "maxPoolAcquisitions")


def _is_async_execution(event: dict[str, object]) -> bool:
    execution_id = event.get("executionId")
    return isinstance(execution_id, str) and execution_id.startswith(_ASYNC_EXECUTION_PREFIX)


def _place_call_sites(windows: TransactionWindows, sql: _Events, thread: str | None, result: _Reacquired) -> None:
    first = windows.first(thread)
    if first is None or not windows.complete:
        return
    sites: list[str] = []
    seen: set[str] = set()
    for event in sql:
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


def _worst_session(request: Request, events: _Events) -> tuple[_Reacquired, str | None] | None:
    """The session of ``request`` that borrowed most, and its thread; ``None`` when a session's borrows are unknown."""
    best: _Reacquired | None = None
    best_thread: str | None = None
    for event in events:
        acquisitions = _session_acquisitions(event)
        if acquisitions is None:
            return None
        nanos = known(event, "acquisitionNanos")
        candidate = _Reacquired(request.request_id, acquisitions, nanos, known(event, "statements"))
        if best is None or (candidate.acquisitions, candidate.acquisition_nanos or -1) > (
            best.acquisitions,
            best.acquisition_nanos or -1,
        ):
            best = candidate
            best_thread = text_or_none(event.get("thread"))
    return None if best is None else (best, best_thread)


def _outbound_complete(snapshot: Snapshot) -> bool:
    """``outboundComplete``: every outbound call was recorded, so a request without one made none."""
    if not snapshot.available(outbound.SOURCE) or snapshot.dropped(outbound.SOURCE):
        return False
    return not snapshot.journaled("ai") or (snapshot.available("ai") and snapshot.dropped("ai") == 0)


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
        "Run the reads in one transaction (or fetch what the response needs in the handler); a read after `commit()` "
        "or `rollback()` begins another transaction and borrows a connection again."
    )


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
            "transaction: none was recorded, one is missing, or a transaction or statement had no monotonic time."
        )
    if sites:
        notes.append(
            f"Call sites are the statements the {noun} ran after its first transaction ended, up to "
            f"{MAX_CALL_SITES} for each, whichever ORM session or DBAPI client issued them."
        )
    if route_incomplete > 0:
        notes.append(left_uncounted(route_incomplete, noun, INCOMPLETE))
    return notes


def _call_sites_cell(result: _Reacquired) -> str:
    if not result.placed:
        return "not placed"
    return ", ".join(result.call_sites) if result.call_sites else "-"


def _rows(reacquired: list[_Reacquired], sites: bool) -> list[list[str]]:
    out: list[list[str]] = []
    for r in reacquired:
        acq_cell = "unknown" if r.acquisition_nanos is None else millis(r.acquisition_nanos)
        stmt_cell = "unknown" if r.statements is None else str(r.statements)
        row = [r.request_id, str(r.acquisitions), acq_cell, stmt_cell]
        if sites:
            row.append(_call_sites_cell(r))
        out.append(row)
    return out


def _finding(
    route: str,
    reacquired: list[_Reacquired],
    measured: int,
    placeable: bool,
    lead_check: str,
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
        what_to_check=[lead_check, REFRESH_CHECK],
        exemplar_request_ids=[r.request_id for r in reacquired[:3]],
        columns=columns,
        rows=_rows(reacquired, sites),
        limitations=_limitations(reacquired, placeable, sites, unplaced, route_incomplete, noun),
        unlisted=None if prominent else listing.ON_REQUEST,
    )


def _evaluate_route(
    snapshot: Snapshot, route: str, requests: list[Request], placeable: bool
) -> tuple[Finding | None, int, int]:
    orm, sql, ai, rest = (events_by_request(snapshot, source) for source in ("orm", "sql", "ai", outbound.SOURCE))
    reacquired: list[_Reacquired] = []
    measured = incomplete = 0
    any_external_call = False
    for request in requests:
        request_id = request.request_id
        if not (sessions := orm.get(request_id)):
            continue
        if (found := _worst_session(request, sessions)) is None:
            incomplete += 1
            continue
        measured += 1
        worst, thread = found
        if worst.acquisitions < MIN_ACQUISITIONS:
            continue
        external_call = request_id in rest or request_id in ai
        # two borrows known to be cheap are the deliberate read, call, write that holds no connection during the call
        if external_call and worst.acquisitions == MIN_ACQUISITIONS and worst.is_cheap:
            continue
        if placeable:
            windows = snapshot.transaction_windows.get(request_id, NO_TRANSACTIONS)
            _place_call_sites(windows, sql.get(request_id, []), thread, worst)
        any_external_call |= external_call
        reacquired.append(worst)
    if not reacquired:
        return None, measured, incomplete
    lead_check = _lead_check(any_external_call, _outbound_complete(snapshot))
    return _finding(route, reacquired, measured, placeable, lead_check, incomplete), measured, incomplete


def evaluate(snapshot: Snapshot) -> Evaluation:
    placeable = all(snapshot.available(s) and snapshot.dropped(s) == 0 for s in ("sql", "transaction"))
    findings: list[Finding] = []
    eligible = unjudged = 0
    for route, requests in requests_by_route(snapshot).items():
        finding, measured, route_incomplete = _evaluate_route(snapshot, route, requests, placeable)
        eligible += measured
        unjudged += route_incomplete
        if finding is not None:
            findings.append(finding)
    return Evaluation(eligible, findings, left_uncounted(unjudged, "request", INCOMPLETE) if unjudged > 0 else None)
