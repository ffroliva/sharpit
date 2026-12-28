"""``readonly-candidate-transaction``: BootUI ``E/insights/ReadOnlyCandidateTransaction.java``.

A route whose committed read-write transactions never changed an entity and never issued a write.

Deviations from BootUI:
- Boundary is the HTTP route (Python has no ``@Transactional`` method).
- Only transactions that end in COMMIT count on SQLAlchemy sessions (closing a read session rolls back SQLAlchemy's
  implicit transaction and has nothing to improve). One that was closed after a write, or after a statement that could
  not be judged, still keeps the route out, as does such a statement outside every transaction: a read-only connection
  would break it.
- BootUI reads the journal's text; here the recorder judged the statement as it was sent (``sqlEffect``,
  ``sqltext.effect``): a call that is not listed, a lock, ``SET`` or a statement too long to scan make the execution
  unjudged, never a candidate.
- A transaction is ORM work when an ORM session used its connection (``ormSession``); one that Core alone committed is
  no candidate, though a write in it keeps the route out.
- An ORM session without a flush is judged: SQLAlchemy calls no flush when nothing is pending, where Hibernate always
  checks. Its statements count for the request, not for each transaction, so all of them must be placed.
- Advice targets SQLAlchemy 2.0 (no ``session.commit()`` for reads; ``execution_options(postgresql_readonly=True)`` on
  PostgreSQL only). Default-list eligibility follows BootUI 2.8.0 (``Outcome.PASSED``, listed by default).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import OrmTotals, no_orm_sessions
from sharpit.engine.collectors.insights.requests import (
    Request,
    count,
    events_by_request,
    ids_withheld,
    requests_by_route,
)
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis, stable_hash
from sharpit.engine.collectors.insights.transaction_windows import NO_TRANSACTIONS, TransactionWindows, Window

KIND = "readonly-candidate-transaction"
TITLE = "Read-write transactions that only read"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm", "transaction", "sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_EXECUTIONS = 3
COLUMNS: tuple[str, ...] = ("Request", "Route", "Entities in the session", "Flush time (ms)", "Transaction (ms)")
WHAT_TO_CHECK: tuple[str, ...] = (
    "Do not call `session.commit()` on a route that only reads: closing the session without committing avoids "
    "unnecessary commit work.",
    "On PostgreSQL only, mark read-only connections with `execution_options(postgresql_readonly=True)` on the "
    "connection or engine (this option is specific to PostgreSQL).",
    "Keep the transaction read-write if other inputs or code paths on this route can write.",
)
LIMITATIONS: tuple[str, ...] = (
    "Based on the retained window only; a route that writes for other inputs must stay read-write.",
    "Judged from the ORM session work and the statements SQL Trace recorded on the transaction's thread while it "
    "was active; a write on another thread or connection, through a connection SQL Trace does not trace, inside a "
    "database trigger, a view, a computed column or a row security policy, or to an external resource such as a "
    "message broker is not seen.",
    "A statement does not show a function, a cast or an operator that the application defined under a built-in name, "
    "such as its own `count(integer)` on PostgreSQL or a SQLite function `count`, nor that `t.f` on PostgreSQL calls a "
    "function `f(t)`: check these before the transaction becomes read-only.",
)


type _Events = list[dict[str, object]]  # of one request and one source


class _Verdict(Enum):
    CLEAN = "clean"
    WROTE = "wrote"
    UNJUDGED = "unjudged"


@dataclass(slots=True)
class _Statements:
    """What the statements inside one transaction window did."""

    placed: int = 0
    wrote: bool = False
    unknown: bool = False


@dataclass(frozen=True, slots=True)
class _Evidence:
    """What a request recorded, read once however many transactions it has."""

    windows: TransactionWindows
    statements: dict[int, _Statements]  # by the id of the window
    outside: _Statements  # those in no transaction that ended
    totals: OrmTotals | None
    whole: bool  # every statement has a place
    orm_whole: bool  # so has every statement that its ORM sessions counted


@dataclass(frozen=True, slots=True)
class _Execution:
    request_id: str
    route: str
    duration_nanos: int
    totals: OrmTotals | None


@dataclass
class _Boundary:
    clean: int = 0
    wrote: int = 0
    unjudged: int = 0
    other_wrote: int = 0
    other_unjudged: int = 0
    executions: list[_Execution] = field(default_factory=list[_Execution])

    @property
    def used_orm(self) -> bool:
        return self.clean + self.wrote + self.unjudged > 0


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "Read-write transactions cannot be placed in a request") or no_orm_sessions(snapshot)


def _is_candidate(tx: Mapping[str, object]) -> bool:
    begun = tx.get("begun", True) is True
    boundary_known = tx.get("boundaryKnown", begun) is True
    savepoint = tx.get("savepoint", False) is True
    nested = tx.get("nested", False) is True
    read_only = tx.get("readOnly", False) is True
    return begun and boundary_known and not savepoint and not nested and not read_only


def _evidence(windows: TransactionWindows, sql: _Events, totals: OrmTotals | None) -> _Evidence:
    statements: dict[int, _Statements] = {id(window): _Statements() for window in windows.windows}
    outside = _Statements()
    orm_placed = 0
    for stmt, containing in windows.containing(sql):
        effect = stmt.get("sqlEffect")
        executed = stmt.get("provenance") == "EXECUTION"
        orm_placed += executed and any(_of_orm_session(window.event) for window in containing)
        for found in [statements[id(window)] for window in containing] or [outside]:
            found.placed += executed
            found.wrote = found.wrote or effect == "write"
            found.unknown = found.unknown or effect not in {"read", "write"}
    return _Evidence(
        windows,
        statements,
        outside,
        totals,
        whole=windows.complete and all(windows.can_place(stmt) for stmt in sql),
        orm_whole=totals is not None and totals.statements is not None and orm_placed >= totals.statements,
    )


def _of_orm_session(tx: Mapping[str, object]) -> bool:
    return tx.get("ormSession") is True


def _holds_another_transaction(window: Window, windows: TransactionWindows) -> bool:
    return any(
        other.independent
        or other.rolled_back
        or other.event.get("rollbackOnly") is True
        or other.event.get("failureClass") is not None
        for other in windows.inside(window)
    )


def _is_implicit_clean_close(tx: Mapping[str, object]) -> bool:
    """SQLAlchemy opens a transaction on every read and rolls it back cleanly when closed without ``commit()``."""
    return (
        tx.get("rolledBack") is True
        and tx.get("rollbackOnly") is not True
        and tx.get("failureClass") is None
        and tx.get("savepoint") is not True
    )


def _verdict(tx: Mapping[str, object], evidence: _Evidence) -> _Verdict:
    window = evidence.windows.of(tx)
    # another transaction's work, its writes included, is mixed into this one's, so none of it is this one's
    mixed = window is not None and _holds_another_transaction(window, evidence.windows)
    found, totals = _Statements() if window is None else evidence.statements[id(window)], evidence.totals
    orm_wrote = _of_orm_session(tx) and totals is not None and (totals.wrote is True or bool(totals.dirty))
    if not mixed and (found.wrote or orm_wrote):
        return _Verdict.WROTE
    judged = (
        window is not None
        and not mixed
        and evidence.whole
        and not found.unknown
        and (tx.get("rolledBack") is not True or _is_implicit_clean_close(tx))
        and tx.get("rollbackOnly") is not True
        and tx.get("failureClass") is None
        and (tx.get("ormSession") is False or (evidence.orm_whole and totals is not None and totals.dirty == 0))
    )
    return _Verdict.CLEAN if judged else _Verdict.UNJUDGED


def _record(boundary: _Boundary, verdict: _Verdict, qualifies: bool, execution: _Execution) -> bool:
    """Count one execution; whether it was judged. One that does not qualify is no evidence, but it is a veto."""
    if not qualifies:
        boundary.other_wrote += verdict is _Verdict.WROTE
        boundary.other_unjudged += verdict is _Verdict.UNJUDGED
        return False
    if verdict is _Verdict.WROTE:
        boundary.wrote += 1
    elif verdict is _Verdict.UNJUDGED:
        boundary.unjudged += 1
    else:
        boundary.clean += 1
        boundary.executions.append(execution)
    return verdict is not _Verdict.UNJUDGED


def _judge_request(request: Request, transactions: _Events, evidence: _Evidence, boundary: _Boundary) -> bool:
    judged = False
    for tx in transactions:
        if tx.get("readOnly") is True:
            continue
        verdict = _verdict(tx, evidence)
        closed = _is_implicit_clean_close(tx)
        if closed and verdict is _Verdict.CLEAN:
            continue
        window = evidence.windows.of(tx)
        worked = verdict is not _Verdict.CLEAN or (window is not None and evidence.statements[id(window)].placed > 0)
        duration = max(0, count(tx.get("durationNanos")) or 0)
        execution = _Execution(request.request_id, request.route, duration, evidence.totals)
        judged |= _record(
            boundary, verdict, not closed and _is_candidate(tx) and _of_orm_session(tx) and worked, execution
        )
    if evidence.outside.wrote:
        boundary.other_wrote += 1
    elif evidence.outside.unknown or not (transactions or evidence.whole):
        boundary.other_unjudged += 1
    return judged


def _unjudged_reason(unjudged: int) -> str:
    pronoun = "it" if unjudged == 1 else "they"
    routes = "its route is" if unjudged == 1 else "their routes are"
    return (
        f"{counted(unjudged, 'execution')} of read-write transactions could not be judged, since {pronoun} "
        "rolled back, had incomplete ORM or SQL evidence, ran a statement whose write effect could not be ruled "
        f"out, or could not be placed against the request's statements, so {routes} not reported."
    )


def _finding(route: str, boundary: _Boundary) -> Finding:
    sufficient = boundary.clean >= MIN_EXECUTIONS
    sentence = (
        f"`{route}` ran {counted(boundary.clean, 'read-write transaction')} that changed no entity and issued no write."
    )
    if not sufficient:
        sentence += f" Reported from {MIN_EXECUTIONS} transactions."
    rows: list[list[str]] = []
    exemplars: list[str] = []
    seen: set[str] = set()
    for exe in boundary.executions:
        if exe.request_id not in seen and len(exemplars) < 3:
            seen.add(exe.request_id)
            exemplars.append(exe.request_id)
        entity_cell = "unknown" if exe.totals is None else exe.totals.entity_cell()
        flush_nanos = None if exe.totals is None else exe.totals.total_flush_nanos
        flush_cell = "unknown" if flush_nanos is None else millis(flush_nanos)
        rows.append([exe.request_id, exe.route, entity_cell, flush_cell, millis(exe.duration_nanos)])
    return Finding(
        key=stable_hash(route),
        subject=route,
        sufficient=sufficient,
        sentence=sentence,
        eligible=boundary.clean,
        affected=boundary.clean,
        what_to_check=list(WHAT_TO_CHECK),
        exemplar_request_ids=exemplars,
        columns=list(COLUMNS),
        rows=rows,
        limitations=list(LIMITATIONS),
    )


def _collect_boundaries(snapshot: Snapshot) -> tuple[dict[str, _Boundary], int]:
    boundaries: dict[str, _Boundary] = {}
    transactions, sql = events_by_request(snapshot, "transaction"), events_by_request(snapshot, "sql")
    eligible = 0
    for route, requests in requests_by_route(snapshot).items():
        if not route.strip() or not any(request.request_id in transactions for request in requests):
            continue
        boundary = boundaries[route] = _Boundary()
        for request in requests:
            events, statements = transactions.get(request.request_id, []), sql.get(request.request_id, [])
            if events or statements:
                totals = snapshot.orm_totals.get(request.request_id)
                windows = snapshot.transaction_windows.get(request.request_id, NO_TRANSACTIONS)
                eligible += _judge_request(request, events, _evidence(windows, statements, totals), boundary)
    return boundaries, eligible


def evaluate(snapshot: Snapshot) -> Evaluation:
    boundaries, eligible = _collect_boundaries(snapshot)
    findings: list[Finding] = []
    unjudged = 0
    examined = False
    for route, boundary in boundaries.items():
        if boundary.wrote > 0 or boundary.other_wrote > 0 or not boundary.used_orm:
            continue
        examined = True
        if boundary.unjudged > 0 or boundary.other_unjudged > 0:
            unjudged += boundary.unjudged + boundary.other_unjudged
        elif boundary.clean > 0:
            findings.append(_finding(route, boundary))
    return Evaluation(
        eligible=eligible,
        findings=findings,
        uncounted=None if unjudged == 0 else _unjudged_reason(unjudged),
        has_eligible_work=examined,
    )
