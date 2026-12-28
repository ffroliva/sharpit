"""``readonly-candidate-transaction``: BootUI ``E/insights/ReadOnlyCandidateTransaction.java``.

A route whose committed read-write transactions never changed an entity and never issued a write.

Deviations from BootUI:
- Boundary is the HTTP route (Python has no ``@Transactional`` method).
- Only transactions that end in COMMIT count on SQLAlchemy sessions (closing a read session rolls back SQLAlchemy's
  implicit transaction and has nothing to improve).
- Statements are classified with ``sql_readability.classify_readonly`` reusing ``sqltext.LEXER``: unknown statements
  (including function calls, ``SELECT ... FOR UPDATE``, and ``nextval``) make the execution unjudged, never a candidate.
- Advice targets SQLAlchemy 2.0 (no ``session.commit()`` for reads; ``execution_options(postgresql_readonly=True)`` on
  PostgreSQL only). Default-list eligibility follows BootUI 2.8.0 (``Outcome.PASSED``, listed by default).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.orm_totals import OrmTotals, no_orm_sessions
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import classify_readonly
from sharpit.engine.collectors.insights.text import counted, millis, stable_hash
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows, Window

KIND = "readonly-candidate-transaction"
TITLE = "Read-write transactions that only read"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"orm", "transaction", "sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_EXECUTIONS = 3
MAX_EXECUTIONS_KEPT = 20  # matches service.MAX_EVIDENCE_ROWS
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
    "database trigger, or to an external resource such as a message broker is not seen.",
)


class _Verdict(Enum):
    CLEAN = "clean"
    WROTE = "wrote"
    UNJUDGED = "unjudged"


@dataclass(frozen=True, slots=True)
class _RequestOrm:
    present: bool
    incomplete: bool
    statements: int
    flushes: int
    dirty: int
    wrote: bool | None

    @property
    def worked(self) -> bool:
        return self.present and (self.incomplete or self.statements > 0 or self.flushes > 0 or self.dirty > 0)


@dataclass(frozen=True, slots=True)
class _TxFacts:
    explicit: bool
    worked: bool
    dirty: int
    wrote: bool | None
    unknown_work: bool
    never_flushed: bool
    expected_statements: int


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


def _request_orm(request: Request) -> _RequestOrm:
    events = request.children.get("orm", ())
    if not events:
        return _RequestOrm(False, False, 0, 0, 0, False)
    incomplete = False
    statements = flushes = dirty = 0
    wrote: bool | None = False
    for event in events:
        if event.get("statementsIncomplete") is True:
            incomplete = True
        stmts = count(event.get("statements"))
        if stmts is None or stmts < 0:
            incomplete = True
        else:
            statements += stmts
        flushes += (
            max(0, count(event.get("flushes")) or 0)
            + max(0, count(event.get("partialFlushes")) or 0)
            + max(0, count(event.get("unknownFlushes")) or 0)
        )
        dirty += max(0, count(event.get("dirtyEntities")) or 0)
        event_wrote = event.get("wrote")
        if event_wrote is True:
            wrote = True
        elif event_wrote is None and wrote is False:
            wrote = None
    return _RequestOrm(True, incomplete, statements, flushes, dirty, wrote)


def _is_candidate(tx: Mapping[str, object]) -> bool:
    begun = tx.get("begun", True) is True
    boundary_known = tx.get("boundaryKnown", begun) is True
    savepoint = tx.get("savepoint", False) is True
    nested = tx.get("nested", False) is True
    read_only = tx.get("readOnly", False) is True
    return begun and boundary_known and not savepoint and not nested and not read_only


def _tx_facts(tx: Mapping[str, object], req_orm: _RequestOrm, placed_in_window: int) -> _TxFacts:
    explicit = "ormStatements" in tx or "ormFlushes" in tx or "ormDirtyEntities" in tx
    if explicit:
        stmts = count(tx.get("ormStatements"))
        flushes = count(tx.get("ormFlushes"))
        dirty = count(tx.get("ormDirtyEntities")) or 0
        worked = (stmts is not None and stmts > 0) or (flushes is not None and flushes > 0) or dirty > 0
        unknown_work = stmts is None or stmts < 0
        never_flushed = _is_candidate(tx) and worked and (flushes is None or flushes <= 0)
        return _TxFacts(True, worked, dirty, False, unknown_work, never_flushed, max(0, stmts or 0))
    worked = req_orm.worked and (req_orm.incomplete or placed_in_window > 0 or req_orm.dirty > 0)
    return _TxFacts(False, worked, req_orm.dirty, req_orm.wrote, req_orm.incomplete, False, req_orm.statements)


def _contains_another_transaction(window: Window, windows: TransactionWindows) -> bool:
    for other in windows.windows:
        if other is window or other.start_nanos < window.start_nanos or other.end_nanos > window.end_nanos:
            continue
        if (
            other.independent
            or other.rolled_back
            or other.event.get("rollbackOnly") is True
            or other.event.get("failureClass") is not None
        ):
            return True
    return False


def _scan_sql(
    window: Window | None, windows: TransactionWindows, sql_events: Sequence[Mapping[str, object]]
) -> tuple[int, int, bool, bool, bool]:
    """Single pass over ``sql_events``: ``(placed_window, placed_total, has_write, has_unknown, all_ok)``."""
    placed_window = 0
    placed_total = 0
    has_write = False
    has_unknown = False
    all_ok = windows.complete
    all_windows = windows.windows
    for stmt in sql_events:
        raw = stmt.get("sql")
        executed = stmt.get("provenance") == "EXECUTION"
        completed = count(stmt.get("completedNanos"))
        if (
            not executed
            or completed is None
            or completed < 0
            or not isinstance(raw, str)
            or not raw.strip()
            or "…" in raw
        ):
            all_ok = False
        if completed is None or completed < 0:
            continue
        in_window = window is not None and window.contains(stmt, completed)
        if executed and (in_window or any(w.contains(stmt, completed) for w in all_windows)):
            placed_total += 1
        if in_window:
            if executed:
                placed_window += 1
            verdict = classify_readonly(raw if isinstance(raw, str) else None)
            if verdict == "write":
                has_write = True
            elif verdict != "read":
                has_unknown = True
    return placed_window, placed_total, has_write, has_unknown, all_ok


def _is_implicit_clean_close(tx: Mapping[str, object], facts: _TxFacts) -> bool:
    """SQLAlchemy opens a transaction on every read and rolls it back cleanly when closed without ``commit()``."""
    return (
        not facts.explicit
        and tx.get("rolledBack") is True
        and tx.get("rollbackOnly") is not True
        and tx.get("failureClass") is None
        and tx.get("savepoint") is not True
    )


def _verdict(
    tx: Mapping[str, object],
    window: Window | None,
    windows: TransactionWindows,
    facts: _TxFacts,
    sql_scan: tuple[int, int, bool, bool, bool],
) -> _Verdict:
    placed_window, placed_total, has_write, has_unknown, all_ok = sql_scan
    mixed = window is not None and _contains_another_transaction(window, windows)
    if not mixed and (facts.dirty > 0 or facts.wrote is True or has_write):
        return _Verdict.WROTE
    placed = placed_window if facts.explicit else placed_total
    if (
        mixed
        or has_unknown
        or facts.unknown_work
        or facts.never_flushed
        or tx.get("rolledBack") is True
        or tx.get("rollbackOnly") is True
        or tx.get("failureClass") is not None
        or window is None
        or not all_ok
        or placed < facts.expected_statements
    ):
        return _Verdict.UNJUDGED
    return _Verdict.CLEAN


def _record(
    boundary: _Boundary,
    verdict: _Verdict,
    qualifies: bool,
    request: Request,
    tx: Mapping[str, object],
) -> int:
    if not qualifies:
        if verdict is _Verdict.WROTE:
            boundary.other_wrote += 1
        elif verdict is _Verdict.UNJUDGED:
            boundary.other_unjudged += 1
        return 0
    if verdict is _Verdict.WROTE:
        boundary.wrote += 1
        return 1
    if verdict is _Verdict.UNJUDGED:
        boundary.unjudged += 1
        return 0
    boundary.clean += 1
    if len(boundary.executions) < MAX_EXECUTIONS_KEPT:
        duration = max(0, count(tx.get("durationNanos")) or 0)
        boundary.executions.append(_Execution(request.request_id, request.route, duration, OrmTotals.of(request)))
    return 1


def _judge_request(request: Request, boundaries: dict[str, _Boundary]) -> int:
    route = request.route
    if not route.strip():
        return 0
    tx_events = request.children["transaction"]
    if not tx_events:
        return 0
    sql_events = request.children["sql"]
    req_orm = _request_orm(request)
    windows: TransactionWindows | None = None
    judged = 0
    for tx in tx_events:
        if tx.get("readOnly") is True:
            continue
        if windows is None:
            windows = TransactionWindows(tx_events, sql_events)
        window = windows.of(tx)
        sql_scan = _scan_sql(window, windows, sql_events)
        facts = _tx_facts(tx, req_orm, sql_scan[0])
        verdict = _verdict(tx, window, windows, facts, sql_scan)
        if _is_implicit_clean_close(tx, facts) and verdict is not _Verdict.WROTE:
            continue
        boundary = boundaries.setdefault(route, _Boundary())
        judged += _record(boundary, verdict, _is_candidate(tx) and facts.worked, request, tx)
    return 1 if judged else 0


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


def evaluate(snapshot: Snapshot) -> Evaluation:
    boundaries: dict[str, _Boundary] = {}
    eligible = 0
    for request in project_requests(snapshot, "orm", "transaction", "sql"):
        eligible += _judge_request(request, boundaries)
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
