"""BootUI v2.6.0 ``UnbatchedWriteLoop.java`` methods: evaluate (60-91), uncounted (93-108), tally (111-169),
grouping (171-189), unitOf (195-204), finding (206-273), Grouping (279-293).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import (
    event_call_site,
    event_duration,
    read_statement,
)
from sharpit.engine.collectors.insights.text import counted, millis, primary_call_site, statement_text
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows
from sharpit.engine.sqltext import MASK

KIND = "unbatched-write-loop"
TITLE = "Unbatched write loops"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset({"transaction"})
IMPLEMENTED = True

MIN_STATEMENTS = 10
MIN_REQUESTS = 2
_OUTSIDE_UNIT = 0

WHAT_TO_CHECK = [
    "If writes go through SQLAlchemy, check whether `executemany()` or a bulk insert/update is used instead "
    "of issuing one statement per row.",
    "With PostgreSQL or MySQL, check whether the driver rewrites a batch into fewer statements, such as "
    "`reWriteBatchedInserts` or `rewriteBatchedStatements`.",
    "If writes go through DB-API, send them with `executemany()`.",
]
COLUMNS = ["Request", "Statement", "Executions", "Time (ms)", "Call site"]


class Grouping(Enum):
    """How a loop's executions were grouped, and what that leaves unsaid."""

    TRANSACTION = "Executions are counted within one transaction."
    NOT_RECORDED = "Transactions are not recorded, so executions are counted per request, not per transaction."
    DROPPED = "Transaction events were dropped, so executions are counted per request, not per transaction."
    OUTSIDE = (
        "Executions ran outside every recorded transaction, so each autocommitted, and they are counted "
        "together per request."
    )
    UNPLACED = (
        "A transaction or statement had no monotonic time, or overlapping independent windows or a thread with no "
        "window prevented placement, so executions are counted per request, not per transaction."
    )


@dataclass(slots=True)
class _Loop:
    request: Request
    fingerprint: str
    grouping: Grouping
    statement: str = ""
    executions: int = 0
    nanos: int = 0
    unknown_time: bool = False
    call_sites: list[str] = field(default_factory=list[str])

    def add(self, event: dict[str, object]) -> None:
        if not self.statement:
            sql = event.get("sql")
            self.statement = statement_text(sql if isinstance(sql, str) else "")
        self.executions += 1
        duration = event_duration(event)
        if duration < 0:
            self.unknown_time = True
        else:
            self.nanos += duration
        self.call_sites.append(event_call_site(event))


@dataclass(frozen=True, slots=True)
class _Tally:
    unreadable: int
    unknown: int
    known: int
    loops: list[_Loop]


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "unbatched writes cannot be placed in a request")


def _batch_size(event: dict[str, object]) -> int | None:
    batch = event.get("batchSize")
    if isinstance(batch, int) and not isinstance(batch, bool) and batch >= 1:
        return batch
    return None


def _collect_writes(request: Request) -> tuple[int, int, int, list[tuple[str, dict[str, object]]]]:
    unreadable = unknown_batch = known = 0
    singles: list[tuple[str, dict[str, object]]] = []
    for event in request.children["sql"]:
        if event.get("provenance") != "EXECUTION" or event.get("failed") is True:
            continue
        statement = event.get("sql")
        if not isinstance(statement, str):
            continue
        stmt = read_statement(statement)
        if not stmt.is_write:
            continue
        if stmt.unreadable_or_compound:
            unreadable += 1
            continue
        batch = _batch_size(event)
        if batch is None:
            unknown_batch += 1
            continue
        known += 1
        if batch == 1:
            singles.append((stmt.fingerprint, event))
    return unreadable, unknown_batch, known, singles


def _grouping(
    windows: TransactionWindows | None,
    events: list[dict[str, object]],
    transactions_recorded: bool,
    transactions_dropped: bool,
) -> Grouping:
    if not transactions_recorded:
        return Grouping.NOT_RECORDED
    if transactions_dropped or windows is None:
        return Grouping.DROPPED
    if not windows.complete:
        return Grouping.UNPLACED
    if not windows.windows:
        return Grouping.OUTSIDE
    return Grouping.TRANSACTION if all(windows.can_place(event) for event in events) else Grouping.UNPLACED


def _unit_of(windows: TransactionWindows, event: dict[str, object]) -> int:
    committing = windows.committing(event)
    if committing is None:
        return _OUTSIDE_UNIT
    for index, window in enumerate(windows.windows, start=1):
        if window is committing:
            return index
    return _OUTSIDE_UNIT


def _shape_loop(
    request: Request,
    fingerprint: str,
    events: list[dict[str, object]],
    windows: TransactionWindows | None,
    transactions_recorded: bool,
    transactions_dropped: bool,
) -> _Loop | None:
    if len(events) < MIN_STATEMENTS:
        return None
    # Whether the shape's own statements can be placed decides how it is grouped, never another shape's.
    grouping = _grouping(windows, events, transactions_recorded, transactions_dropped)
    units: dict[int, _Loop] = {}
    for event in events:
        unit = _unit_of(windows, event) if grouping is Grouping.TRANSACTION and windows is not None else _OUTSIDE_UNIT
        # Statements outside every recorded transaction form one unit, so an unrelated transaction never changes it.
        loop_grouping = Grouping.OUTSIDE if unit == _OUTSIDE_UNIT and grouping is Grouping.TRANSACTION else grouping
        loop = units.get(unit)
        if loop is None:
            loop = units[unit] = _Loop(request, fingerprint, loop_grouping)
        loop.add(event)
    best = max(units.values(), key=lambda item: item.executions)
    return best if best.executions >= MIN_STATEMENTS else None


def _tally(request: Request, transactions_recorded: bool, transactions_dropped: bool) -> _Tally:
    unreadable, unknown_batch, known, singles = _collect_writes(request)
    if len(singles) < MIN_STATEMENTS:
        return _Tally(unreadable, unknown_batch, known, [])
    windows = (
        TransactionWindows(request.children["transaction"], request.children["sql"])
        if transactions_recorded and not transactions_dropped
        else None
    )
    by_shape: dict[str, list[dict[str, object]]] = {}
    for fingerprint, event in singles:
        by_shape.setdefault(fingerprint, []).append(event)
    loops = [
        loop
        for fingerprint, events in by_shape.items()
        if (loop := _shape_loop(request, fingerprint, events, windows, transactions_recorded, transactions_dropped))
        is not None
    ]
    return _Tally(unreadable, unknown_batch, known, loops)


def _sentence(
    route: str,
    statement: str,
    loops: list[_Loop],
    eligible: int,
    sufficient: bool,
) -> str:
    shown_statement = f"`{statement}`" if MASK not in statement else "one write statement shape"
    if sufficient:
        return (
            f"`{route}` ran {shown_statement} {MIN_STATEMENTS} or more times, each without a DBAPI batch, "
            f"in {len(loops)} of {counted(eligible, 'request')}, up to {loops[0].executions} times in one."
        )
    return (
        f"`{route}`: {len(loops)} of {MIN_REQUESTS} requests needed to report {shown_statement} run "
        f"{MIN_STATEMENTS} or more times without a DBAPI batch."
    )


def _total_time_text(total: int, unknown_time: bool) -> str:
    if unknown_time:
        return "Total time is unknown."
    if total > 0:
        return f"Total time is {millis(total)} ms, summed across affected requests."
    return "Total time is unmeasured: every execution was recorded as 0."


def _limitations(loops: list[_Loop], total: int, unknown_time: bool) -> list[str]:
    groupings = dict.fromkeys(loop.grouping for loop in loops)
    return [
        "Counts executions the database ran with a batch size of one: a statement sent in a DBAPI batch is "
        "not counted, and neither is one whose batch size is unknown.",
        *(grouping.value for grouping in groupings),
        _total_time_text(total, unknown_time),
        "CTE-headed writes and procedure calls are not classified as writes, so no finding does not prove "
        "read-only behavior.",
    ]


def _finding_row(loop: _Loop, statement: str) -> list[str]:
    duration_text = "unknown" if loop.unknown_time else millis(loop.nanos)
    return [
        loop.request.request_id,
        statement,
        str(loop.executions),
        duration_text,
        primary_call_site(loop.call_sites),
    ]


def _finding(route: str, loops: list[_Loop], eligible: int) -> Finding:
    ordered = sorted(loops, key=lambda loop: loop.executions, reverse=True)
    statement = ordered[0].statement
    sufficient = len(ordered) >= MIN_REQUESTS
    unknown_time = any(loop.unknown_time for loop in ordered)
    total = sum(loop.nanos for loop in ordered)
    return Finding(
        key=f"{route}:{ordered[0].fingerprint}",
        subject=route,
        sufficient=sufficient,
        sentence=_sentence(route, statement, ordered, eligible, sufficient),
        eligible=eligible,
        affected=len(ordered),
        what_to_check=WHAT_TO_CHECK,
        exemplar_request_ids=[loop.request.request_id for loop in ordered[:3]],
        columns=COLUMNS,
        rows=[_finding_row(loop, statement) for loop in ordered],
        limitations=_limitations(ordered, total, unknown_time),
    )


def _uncounted_reason(unreadable: int, unknown_batch: int) -> str | None:
    reasons: list[str] = []
    if unreadable:
        reasons.append(
            f"{counted(unreadable, 'statement')} that might be a write could not be read, so "
            f"{'it is' if unreadable == 1 else 'they are'} not counted as unbatched."
        )
    if unknown_batch:
        reasons.append(
            f"{counted(unknown_batch, 'executed write')} had no recorded batch size, so "
            f"{'it is' if unknown_batch == 1 else 'they are'} not counted as unbatched."
        )
    return " ".join(reasons) or None


def evaluate(snapshot: Snapshot) -> Evaluation:
    transactions_recorded = snapshot.available("transaction")
    transactions_dropped = transactions_recorded and snapshot.dropped("transaction") > 0
    requests = project_requests(snapshot, "sql", "transaction")
    routes: dict[str, dict[str, list[_Loop]]] = {}
    route_eligible: dict[str, int] = {}
    eligible = unreadable = unknown_batch = 0
    for request in requests:
        tally = _tally(request, transactions_recorded, transactions_dropped)
        unreadable += tally.unreadable
        unknown_batch += tally.unknown
        if tally.known == 0:
            continue
        eligible += 1
        route_eligible[request.route] = route_eligible.get(request.route, 0) + 1
        for loop in tally.loops:
            routes.setdefault(request.route, {}).setdefault(loop.fingerprint, []).append(loop)
    findings = [
        _finding(route, loops, route_eligible[route]) for route, shapes in routes.items() for loops in shapes.values()
    ]
    return Evaluation(eligible, findings, _uncounted_reason(unreadable, unknown_batch))
