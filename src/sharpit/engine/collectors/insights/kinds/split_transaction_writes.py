"""``split-transaction-writes``: BootUI ``E/insights/SplitTransactionWrites.java``.

Executed writes across named data sources or recorded transaction boundaries, plus detached read-then-write updates
across two independent transactions. Temporal placement does not establish resource ownership or atomicity.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from sharpit.engine.capture.journal import display_shape
from sharpit.engine.capture.request_journal.sql_tables import sql_tables, write_target
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import MASKED_NAME, MASKED_READ, read_statement
from sharpit.engine.collectors.insights.text import counted, stable_hash, statement_ref, statement_text, unit
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows, Window

KIND = "split-transaction-writes"
TITLE = "Write atomicity to verify"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql", "transaction"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

AUTOCOMMIT = "autocommit"
MIN_READ_THEN_WRITE = 3
_DETACHED_VERBS = frozenset({"update", "delete", "merge"})
_MASKED_TARGET = re.compile(rf"\b(?:update|delete\s+from|merge\s+into)\s+{MASKED_NAME}", re.IGNORECASE)
COLUMNS = ["Request", "Recorded groups", "Boundaries"]
WHAT_TO_CHECK = [
    "If these writes must succeed together, verify which databases and sessions own "
    "them and whether one transaction or a two-phase commit covers them.",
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
        self.statements.append(statement_ref(sql if isinstance(sql, str) else ""))

    def describe(self) -> str:
        if not self.placed:
            position = "transaction placement unavailable"
        elif self.transaction is None:
            position = f"outside recorded transactions ({AUTOCOMMIT} candidate)"
        else:
            if self.transaction.independent:
                kind = "physical boundary "
            elif self.transaction.savepoint:
                kind = "savepoint "
            else:
                kind = "boundary "
            outcome = " (rollback recorded)" if self.transaction.rolled_back else " (no rollback reported)"
            position = f"recorded {kind}{self.boundary_number}{outcome}"
        source = "unknown data source" if self.data_source is None else f"`{self.data_source}`"
        return f"{source}, {position}: {counted(len(self.statements), 'write')}, first {self.statements[0]}"


@dataclass(frozen=True, slots=True)
class _DetachedMerge:
    table: str
    table_visible_in_shape: bool
    sources_known: bool
    read_boundary_number: int
    write_boundary_number: int
    read_statement: str
    write_statement: str
    reselected_on_merge: bool

    def describe(self) -> str:
        verb = "re-selected and wrote" if self.reselected_on_merge else "wrote"
        return (
            f"boundary {self.read_boundary_number} read {self.read_statement}; "
            f"boundary {self.write_boundary_number} {verb} {self.write_statement}"
        )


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


def _common_write_boundary(writes: list[dict[str, object]], windows: TransactionWindows) -> Window | None:
    """The single independent, committed boundary shared by every write, or None."""
    write_boundary: Window | None = None
    for write in writes:
        boundary = _boundary(windows, write)
        if boundary is None or not boundary.independent or boundary.rolled_back:
            return None
        if write_boundary is None:
            write_boundary = boundary
        elif write_boundary is not boundary:
            return None
    return write_boundary


def _detached_write_targets(writes: list[dict[str, object]]) -> tuple[dict[str, dict[str, object]], bool]:
    """Tables written by detached DML statements, and whether any written table's name is masked."""
    write_by_table: dict[str, dict[str, object]] = {}
    masked_target = False
    for write in writes:
        sql = write.get("sql")
        if not isinstance(sql, str) or read_statement(sql).dml_verb not in _DETACHED_VERBS:
            continue
        if _MASKED_TARGET.search(sql) is not None:
            masked_target = True
        elif target := write_target(sql):
            write_by_table.setdefault(target, write)
    return write_by_table, masked_target


def _single_write_boundary(
    writes: list[dict[str, object]],
    windows: TransactionWindows,
) -> tuple[Window, dict[str, dict[str, object]], bool] | None:
    """The one committed boundary of every write, its written tables, and whether a written table's name is masked."""
    write_boundary = _common_write_boundary(writes, windows)
    if write_boundary is None:
        return None
    write_by_table, masked_target = _detached_write_targets(writes)
    if not (write_by_table or masked_target):
        return None
    return write_boundary, write_by_table, masked_target


def _placed_select_sql(event: dict[str, object], windows: TransactionWindows) -> tuple[str, str] | None:
    if event.get("provenance") != "EXECUTION" or event.get("failed") is True:
        return None
    sql = event.get("sql")
    if not isinstance(sql, str) or not read_statement(sql).is_select or not windows.can_place(event):
        return None
    return sql, display_shape(sql)


def _finished_read(boundary: Window) -> bool:
    """Whether ``boundary`` ended without a recorded failure. SQLAlchemy rolls back a read-only session that is closed
    without a commit, so a rollback alone does not discard the read; a rollback with a recorded failure does. A read an
    application exception rolled back records no failure, so a later session's write is still reported."""
    return not boundary.rolled_back or boundary.event.get("failureClass") is None


def _earlier_reads(
    sql_events: list[dict[str, object]], windows: TransactionWindows, write_boundary: Window
) -> Iterator[tuple[dict[str, object], str, str, Window]]:
    """Each SELECT of an independent transaction that ended before ``write_boundary``: event, text, shape, boundary."""
    for event in sql_events:
        if (parsed := _placed_select_sql(event, windows)) is None:
            continue
        boundary = _boundary(windows, event)
        if (
            boundary is not None
            and boundary is not write_boundary
            and boundary.independent
            and boundary.end_nanos <= write_boundary.start_nanos
            and _finished_read(boundary)
        ):
            yield event, *parsed, boundary


def _matching_write(
    read: dict[str, object], sql: str, write_by_table: dict[str, dict[str, object]]
) -> tuple[str, dict[str, object], bool] | None:
    """The first table ``read`` names that was written, its write, and whether both name one data source."""
    read_source = _data_source(read)
    for table in sql_tables(MASKED_READ.sub(" ", sql)):  # "from public.?" names no table
        if (write := write_by_table.get(table)) is None:
            continue
        write_source = _data_source(write)
        known = read_source is not None and write_source is not None
        if not known or read_source == write_source:
            return table, write, known
    return None


def _detached_read_then_write(
    request: Request,
    writes: list[dict[str, object]],
    windows: TransactionWindows,
) -> tuple[_DetachedMerge | None, bool]:
    """The read-then-write of ``request``, and whether masked table names kept it from being judged."""
    if request.children.get("rest-client") or request.children.get("ai"):
        return None, False
    target_info = _single_write_boundary(writes, windows)
    if target_info is None:
        return None, False
    write_boundary, write_by_table, masked_target = target_info
    sql_events = request.children["sql"]
    masked_read = False
    for event, sql, shape, read_boundary in _earlier_reads(sql_events, windows, write_boundary):
        masked_read = masked_read or MASKED_READ.search(sql) is not None
        if (match := _matching_write(event, sql, write_by_table)) is None:
            continue
        table, write, sources_known = match
        merge_selects = {
            parsed[1]
            for other in sql_events
            if (parsed := _placed_select_sql(other, windows)) is not None
            and _boundary(windows, other) is write_boundary
        }
        write_sql = str(write.get("sql"))
        return _DetachedMerge(
            table=table,
            table_visible_in_shape=all(table in statement_text(text).lower() for text in (sql, write_sql)),
            sources_known=sources_known,
            read_boundary_number=windows.windows.index(read_boundary) + 1,
            write_boundary_number=windows.windows.index(write_boundary) + 1,
            read_statement=statement_ref(sql),
            write_statement=statement_ref(write_sql),
            reselected_on_merge=shape in merge_selects,
        ), False
    return None, masked_target and masked_read


@dataclass(frozen=True, slots=True)
class _Judged:
    eligible: bool = False
    unplaced: bool = False
    row: list[str] | None = None
    merge: _DetachedMerge | None = None
    masked_tables: bool = False


def _evaluate_request(request: Request) -> _Judged:
    writes = [event for event in request.children["sql"] if _committed_write(event)]
    if not writes:
        return _Judged()
    windows = TransactionWindows(request.children["transaction"], request.children["sql"])
    placed = all(windows.can_place(write) for write in writes)
    multiple_sources = _multiple_named_sources(writes)
    units, split_candidates, boundary_known = _group_writes(writes, windows, placed, multiple_sources)
    split = multiple_sources or len(split_candidates) >= 2
    if not boundary_known and not split:
        return _Judged(unplaced=True)
    if split:
        row = [request.request_id, str(len(units)), "; ".join(u.describe() for u in units.values())]
        return _Judged(eligible=True, row=row)
    merge, masked_tables = _detached_read_then_write(request, writes, windows) if placed else (None, False)
    return _Judged(eligible=True, merge=merge, masked_tables=masked_tables)


def _finding(route: str, rows: list[list[str]], eligible: int, unplaced: int) -> Finding:
    most = max((int(row[1]) for row in rows), default=2)
    groups = "2" if most == 2 else f"up to {most}"
    sentence = (
        f"`{route}` recorded writes in {groups} groups across data sources or recorded transaction boundaries "
        f"in {len(rows)} of {counted(eligible, unit(route))} that wrote; their required atomicity needs verification."
    )
    limitations = [
        "Groups use captured data-source names and recorded boundaries matched by monotonic time and "
        "thread name, not proven database or session ownership. Shared connections "
        "and two-phase commit are not established or excluded.",
        "A write outside recorded transactions is an autocommit candidate, not proof; manual DBAPI "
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


def _outbound_complete(snapshot: Snapshot) -> bool:
    return (
        snapshot.available("rest-client")
        and snapshot.dropped("rest-client") == 0
        and (not snapshot.journaled("ai") or (snapshot.available("ai") and snapshot.dropped("ai") == 0))
    )


def _read_then_write_limitations(
    sources_known: bool, outbound_complete: bool, unplaced: int, unit_name: str
) -> list[str]:
    limitations = [
        "Boundaries are matched by monotonic time and thread name. A version column (`version_id_col`) or an update "
        "computed in the database, such as `SET balance = balance + 1`, can already prevent a lost update; neither "
        "is detected here."
    ]
    if not sources_known:
        limitations.append(
            "The data source of these statements is not recorded, so tables with the same name in two databases are "
            "not told apart."
        )
    if not outbound_complete:
        limitations.append(
            "Outbound HTTP or AI call capture is disabled or incomplete, so an external call between "
            "the two transactions could not be ruled out."
        )
    if unplaced > 0:
        limitations.append(
            f"{counted(unplaced, unit_name)} could not be placed against transaction boundaries and "
            f"{'is' if unplaced == 1 else 'are'} not counted."
        )
    return limitations


def _read_then_write_finding(
    route: str,
    display_table: str | None,
    key_table: str,
    sources_known: bool,
    rows: list[list[str]],
    eligible: int,
    unplaced: int,
    snapshot: Snapshot,
) -> Finding:
    sufficient = len(rows) >= MIN_READ_THEN_WRITE
    unit_name = unit(route)
    if sources_known:
        target_phrase = f"`{display_table}`" if display_table is not None else "the same table"
        updated, condition = "it", ""
    else:
        target_phrase = f"`{display_table}`" if display_table is not None else "a table"
        updated, condition = "a table with the same name", "if both are one table, "
    suffix = (
        f"; {condition}concurrent work can overwrite changes between the two transactions."
        if sufficient
        else f" ({MIN_READ_THEN_WRITE} {unit_name}s needed to establish a pattern)."
    )
    sentence = (
        f"`{route}` read {target_phrase} in one transaction and updated {updated} in a second transaction "
        f"in {len(rows)} of {counted(eligible, unit_name)} that wrote{suffix}"
    )
    outbound_complete = _outbound_complete(snapshot)
    limitations = _read_then_write_limitations(sources_known, outbound_complete, unplaced, unit_name)
    checks = [
        "To prevent concurrent lost updates, guard the write with a `version_id_col` version column, a "
        "`SELECT ... FOR UPDATE` (`with_for_update()`) in the transaction that writes, or an atomic conditional "
        "`UPDATE`.",
        (
            "If no external call separates the read and update, run both in one `Session` and one transaction, so "
            "the loaded object is changed without being detached and selected again."
            if outbound_complete
            else "Verify no outbound HTTP or AI call runs between the two transactions before combining "
            "them into one `Session` transaction."
        ),
    ]
    return Finding(
        key=f"{route}:read-then-write:{stable_hash(key_table)}",
        subject=route,
        sufficient=sufficient,
        sentence=sentence,
        eligible=eligible,
        affected=len(rows),
        what_to_check=checks,
        exemplar_request_ids=[row[0] for row in rows[:3]],
        columns=COLUMNS,
        rows=rows,
        limitations=limitations,
        unlisted=None if sufficient else listing.ON_REQUEST,
    )


@dataclass(frozen=True, slots=True)
class _RouteEvaluation:
    findings: list[Finding]
    eligible: int
    unplaced: int
    masked_tables: int


def _evaluate_route(route: str, route_requests: list[Request], snapshot: Snapshot) -> _RouteEvaluation:
    route_eligible = 0
    unplaced = 0
    masked_tables = 0
    rows: list[list[str]] = []
    read_then_write_by_table: dict[str, list[list[str]]] = {}
    visible_table_name: dict[str, bool] = {}
    sources_known: dict[str, bool] = {}
    for request in route_requests:
        judged = _evaluate_request(request)
        route_eligible += int(judged.eligible)
        unplaced += int(judged.unplaced)
        masked_tables += int(judged.masked_tables)
        if judged.row is not None:
            rows.append(judged.row)
        elif (merge := judged.merge) is not None:
            sources_known[merge.table] = sources_known.get(merge.table, True) and merge.sources_known
            visible_table_name[merge.table] = visible_table_name.get(merge.table, True) and merge.table_visible_in_shape
            read_then_write_by_table.setdefault(merge.table, []).append([request.request_id, "2", merge.describe()])
    findings: list[Finding] = []
    if rows:
        findings.append(_finding(route, rows, route_eligible, unplaced))
    for table, merge_rows in read_then_write_by_table.items():
        display_table = table if visible_table_name.get(table) else None
        findings.append(
            _read_then_write_finding(
                route, display_table, table, sources_known[table], merge_rows, route_eligible, unplaced, snapshot
            )
        )
    return _RouteEvaluation(findings=findings, eligible=route_eligible, unplaced=unplaced, masked_tables=masked_tables)


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "sql", "transaction", "rest-client", "ai"):
        by_route.setdefault(request.route, []).append(request)
    findings: list[Finding] = []
    eligible = 0
    uncounted = 0
    masked_tables = 0
    for route, route_requests in by_route.items():
        result = _evaluate_route(route, route_requests, snapshot)
        findings.extend(result.findings)
        eligible += result.eligible
        uncounted += result.unplaced
        masked_tables += result.masked_tables
    reasons: list[str] = []
    if uncounted > 0:
        reasons.append(
            f"{counted(uncounted, 'request')} had writes whose transaction timing or boundary ownership could not be "
            "established and are not counted. Captured multi-data-source and known split-boundary facts remain "
            "included."
        )
    if masked_tables > 0:
        reasons.append(
            f"{counted(masked_tables, 'request')} read and then updated tables whose quoted names are masked, so "
            f"read-then-write was not judged for {'it' if masked_tables == 1 else 'them'}."
        )
    return Evaluation(eligible, findings, " ".join(reasons) or None)
