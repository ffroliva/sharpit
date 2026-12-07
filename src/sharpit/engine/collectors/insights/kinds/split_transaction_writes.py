"""``split-transaction-writes``: BootUI ``E/insights/SplitTransactionWrites.java:19-241``.

Executed writes across named data sources or recorded transaction boundaries. Temporal placement does not establish
resource ownership or atomicity.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement
from sharpit.engine.collectors.insights.text import counted, statement_text, unit
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows, Window

KIND = "split-transaction-writes"
TITLE = "Write atomicity to verify"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql", "transaction"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

AUTOCOMMIT = "autocommit"
COLUMNS = ["Request", "Recorded groups", "Boundaries"]
WHAT_TO_CHECK = [
    "If these writes must succeed together, verify which resources and transaction managers own "
    "them and whether one transaction or coordinated JTA/XA work covers them.",
    "If one is meant to commit alone, such as an audit or outbox write, check that a failure "
    "after it leaves consistent data.",
]


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "writes cannot be placed in a request")


def _data_source(event: dict[str, object]) -> str | None:
    ds = event.get("dataSource")
    return ds if isinstance(ds, str) and ds.strip() else None


def _committed_write(event: dict[str, object]) -> bool:
    if event.get("provenance") != "EXECUTION" or event.get("failed") is True:
        return False
    statement = event.get("sql")
    return isinstance(statement, str) and read_statement(statement).is_write


def _boundary(windows: TransactionWindows, write: dict[str, object]) -> Window | None:
    inner = windows.innermost(write)
    if inner is not None and not inner.boundary_known:
        return inner
    committing = windows.committing(write)
    return inner if committing is None else committing


class _Unit:
    def __init__(self, data_source: str | None, transaction: Window | None, boundary_number: int, placed: bool) -> None:
        self.data_source = data_source
        self.transaction = transaction
        self.boundary_number = boundary_number
        self.placed = placed
        self.statements: list[str] = []

    def add(self, write: dict[str, object]) -> None:
        sql = write.get("sql")
        self.statements.append(statement_text(sql if isinstance(sql, str) else ""))

    def describe(self) -> str:
        if not self.placed:
            position = "transaction placement unavailable"
        elif self.transaction is None:
            position = f"outside recorded transactions ({AUTOCOMMIT} candidate)"
        else:
            kind = (
                "physical boundary "
                if self.transaction.independent
                else "savepoint "
                if self.transaction.savepoint
                else "boundary "
            )
            outcome = " (rollback recorded)" if self.transaction.rolled_back else " (no rollback reported)"
            position = f"recorded {kind}{self.boundary_number}{outcome}"
        source = "unknown data source" if self.data_source is None else f"`{self.data_source}`"
        return f"{source}, {position}: {counted(len(self.statements), 'write')}, first `{self.statements[0]}`"


def _multiple_named_sources(writes: list[dict[str, object]]) -> bool:
    return len({ds for write in writes if (ds := _data_source(write)) is not None}) >= 2


def _position(boundary: Window | None, write: dict[str, object], placed: bool) -> object:
    if boundary is not None:
        return boundary
    return id(write) if placed else None


def _add_to_unit(
    units: dict[tuple[str | None, object], _Unit],
    data_source: str | None,
    position: object,
    boundary: Window | None,
    boundaries: tuple[Window, ...],
    placed: bool,
    write: dict[str, object],
) -> None:
    key = (data_source, position)
    if key not in units:
        boundary_number = 0 if boundary is None else boundaries.index(boundary) + 1
        units[key] = _Unit(data_source, boundary, boundary_number, placed)
    units[key].add(write)


def _group_writes(
    writes: list[dict[str, object]],
    windows: TransactionWindows,
    placed: bool,
    multiple_sources: bool,
) -> tuple[dict[tuple[str | None, object], _Unit], set[object], bool]:
    units: dict[tuple[str | None, object], _Unit] = {}
    split_candidates: set[object] = set()
    boundaries = windows.windows
    boundary_known = placed
    for write in writes:
        boundary = _boundary(windows, write) if placed else None
        if boundary is not None and not boundary.independent:
            boundary_known = False
        rolled_back = boundary is not None and boundary.rolled_back
        if rolled_back and not multiple_sources:
            continue
        position = _position(boundary, write, placed)
        if placed and not rolled_back and (boundary is None or boundary.independent):
            split_candidates.add(position)
        _add_to_unit(units, _data_source(write), position, boundary, boundaries, placed, write)
    return units, split_candidates, boundary_known


def _evaluate_request(request: Request, *, transactions_dropped: bool = False) -> tuple[bool, bool, list[str] | None]:
    writes = [event for event in request.children["sql"] if _committed_write(event)]
    if not writes:
        return False, False, None
    windows = TransactionWindows(request.children["transaction"], request.children["sql"])
    placed = not transactions_dropped and all(windows.can_place(write) for write in writes)
    multiple_sources = _multiple_named_sources(writes)
    units, split_candidates, boundary_known = _group_writes(writes, windows, placed, multiple_sources)
    split = multiple_sources or len(split_candidates) >= 2
    if not boundary_known and not split:
        return False, True, None
    row = [request.request_id, str(len(units)), "; ".join(u.describe() for u in units.values())] if split else None
    return True, False, row


def _finding(route: str, rows: list[list[str]], eligible: int, unplaced: int) -> Finding:
    most = max((int(row[1]) for row in rows), default=2)
    groups = "2" if most == 2 else f"up to {most}"
    sentence = (
        f"`{route}` recorded writes in {groups} groups across data sources or recorded transaction boundaries "
        f"in {len(rows)} of {counted(eligible, unit(route))} that wrote; their required atomicity needs verification."
    )
    limitations = [
        "Groups use captured data-source names and recorded boundaries matched by monotonic time and "
        "thread name, not proven physical-resource or transaction-manager ownership. Shared resources "
        "and JTA/XA coordination are not established or excluded.",
        "A write outside recorded transactions is an autocommit candidate, not proof; manual JDBC "
        "transactions and uncaptured boundaries are not recognized. A recorded commit or rollback does "
        "not establish the outcome of every resource's writes.",
    ]
    if unplaced > 0:
        limitations.append(
            f"{counted(unplaced, 'request')} could not be judged from transaction timing or boundary ownership and "
            f"{'is' if unplaced == 1 else 'are'} not counted."
        )
    return Finding(
        key=route,
        subject=route,
        sufficient=True,
        sentence=sentence,
        eligible=eligible,
        affected=len(rows),
        what_to_check=WHAT_TO_CHECK,
        exemplar_request_ids=[row[0] for row in rows[:3]],
        columns=COLUMNS,
        rows=rows,
        limitations=limitations,
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    transactions_dropped = snapshot.dropped("transaction") > 0
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "sql", "transaction"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    uncounted = 0
    for route, route_requests in by_route.items():
        route_eligible = 0
        unplaced = 0
        rows: list[list[str]] = []
        for request in route_requests:
            is_eligible, is_unplaced, row = _evaluate_request(request, transactions_dropped=transactions_dropped)
            route_eligible += int(is_eligible)
            unplaced += int(is_unplaced)
            if row is not None:
                rows.append(row)
        eligible += route_eligible
        uncounted += unplaced
        if rows:
            findings.append(_finding(route, rows, route_eligible, unplaced))
    uncounted_reason = (
        None
        if uncounted == 0
        else f"{counted(uncounted, 'request')} had writes whose transaction timing or boundary ownership could not be "
        "established and are not counted. Captured multi-data-source and known split-boundary facts remain included."
    )
    return Evaluation(eligible, findings, uncounted_reason, has_eligible_work=transactions_dropped and uncounted > 0)
