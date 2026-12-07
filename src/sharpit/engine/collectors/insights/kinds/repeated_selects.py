"""``repeated-selects``: BootUI v2.4.0 ``RepeatedSelects.java`` evaluate (126-187), finding (189-330).

The finding names a statement shape because SQL names and values can trigger the free-text masker.
"""

from __future__ import annotations

from collections.abc import Sequence

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import (
    event_call_site,
    event_duration,
    event_start,
    read_statement,
)
from sharpit.engine.collectors.insights.text import (
    HIGH_REPEAT_KEEP,
    MIN_REQUESTS,
    UNDER_DEFAULT_FLOOR,
    counted,
    millis,
    primary_call_site,
)
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows
from sharpit.engine.sqltext import MASK

_RepeatRow = tuple[str, int, str, str, str]

KIND = "repeated-selects"
TITLE = "Repeated SELECTs"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset({"transaction"})
IMPLEMENTED = True

MIN_REPEATS = 5

WHAT_TO_CHECK = [
    "Open an exemplar request in Live Activity and check whether each repeat loads the children "
    "of one row the first statement returned.",
    "If it does, load them with one statement, such as a join or an IN list, in SQL Trace's call site.",
]
COLUMNS = ["Request", "Executions", "Time (ms)", "Call site", "Phase", "In transaction"]


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "repeated SELECTs cannot be placed in a request")


def _transaction_label(event: dict[str, object], windows: TransactionWindows | None) -> str:
    if windows is None or not windows.can_place(event):
        return "unknown"
    return "no" if windows.innermost(event) is None else "yes"


def _merge_label(current: str, next_label: str) -> str:
    return current if current == next_label else "mixed"


def _record_repeat(
    event: dict[str, object],
    request_id: str,
    counts: dict[str, list[_RepeatRow]],
    first: str | None,
    windows: TransactionWindows | None,
) -> tuple[str | None, int]:
    sql = event.get("sql")
    if not isinstance(sql, str):
        return first or "", 0 if event.get("failed") is True else 1
    stmt = read_statement(sql)
    if first is None:
        first = stmt.fingerprint
    if event.get("failed") is True:
        return first, 0
    if stmt.unreadable_or_compound:
        return first, 1
    if stmt.is_select and stmt.fingerprint != first:
        counts.setdefault(stmt.fingerprint, []).append(
            (
                request_id,
                event_duration(event),
                event_call_site(event),
                stmt.normalized,
                _transaction_label(event, windows),
            )
        )
    return first, 0


def _request_repeats(request: Request, transactions_placeable: bool) -> tuple[dict[str, list[_RepeatRow]], int]:
    windows = (
        TransactionWindows(request.children["transaction"], request.children["sql"]) if transactions_placeable else None
    )
    first: str | None = None
    counts: dict[str, list[_RepeatRow]] = {}
    unread = 0
    events = request.children["sql"]
    if len(events) > 1:
        events = sorted(events, key=event_start)
    for event in events:
        if event.get("provenance") == "EXECUTION":
            first, unread_event = _record_repeat(event, request.request_id, counts, first, windows)
            unread += unread_event
    return counts, unread


def _unverified(event: dict[str, object]) -> bool:
    return event.get("provenance") != "EXECUTION"


def _sql_execution_eligible(request: Request, snapshot: Snapshot) -> bool:
    """Observed executions remain usable even when a zero-statement check cannot be established."""
    sql = request.children["sql"]
    if any(event.get("provenance") == "EXECUTION" for event in sql):
        return True
    if sql or not snapshot.available("connection"):
        return False
    if not snapshot.sql_capture_recorded or not snapshot.sql_capture_complete:
        return False
    connections = request.children["connection"]
    return bool(connections) and all(
        count(conn.get("statements")) == 0 and isinstance(conn.get("dataSource"), str) and bool(conn.get("dataSource"))
        for conn in connections
    )


def _group_repeats(
    requests: Sequence[Request],
    transactions_placeable: bool,
) -> tuple[dict[tuple[str, str], list[_RepeatRow]], dict[str, int], set[str], int]:
    groups: dict[tuple[str, str], list[_RepeatRow]] = {}
    route_counts: dict[str, int] = {}
    unverified_requests: set[str] = set()
    unread = 0
    for request in requests:
        route_counts[request.route] = route_counts.get(request.route, 0) + 1
        if any(_unverified(event) for event in request.children["sql"]):
            unverified_requests.add(request.request_id)
        counts, skipped = _request_repeats(request, transactions_placeable)
        unread += skipped
        for fingerprint, rows in counts.items():
            if len(rows) >= MIN_REPEATS:
                groups.setdefault((request.route, fingerprint), []).extend(rows)
    return groups, route_counts, unverified_requests, unread


def _sentence(
    route: str,
    shape: str,
    runs: list[list[_RepeatRow]],
    eligible: int,
    sufficient: bool,
) -> str:
    first_event_shape = f"`{shape}`" if MASK not in shape else "a repeated SELECT statement shape"
    if sufficient:
        return (
            f"`{route}` ran {first_event_shape} {MIN_REPEATS} or more times after another statement in "
            f"{len(runs)} of {counted(eligible, 'request')}, up to {len(runs[0])} times in one."
        )
    return (
        f"`{route}`: {len(runs)} of {MIN_REQUESTS} requests needed to report {first_event_shape} "
        f"repeated {MIN_REPEATS} or more times."
    )


def _total_time_text(total: int, known: bool) -> str:
    if not known:
        return "Total repeat time is unknown."
    if total > 0:
        return f"Total repeat time is {millis(total)} ms, summed across affected requests."
    return "Total repeat time is unmeasured: every execution was recorded as 0."


def _limitations(
    rows: list[_RepeatRow],
    runs: list[list[_RepeatRow]],
    sufficient: bool,
    has_unverified: bool,
    transactions_dropped: bool,
) -> list[str]:
    known = all(row[1] >= 0 for row in rows)
    total = sum(max(0, row[1]) for row in rows)
    under_floor = not sufficient and 0 < total < 50_000_000 and max(map(len, runs)) < HIGH_REPEAT_KEEP and known
    limitations = ["Counts statements the request ran; a statement Hibernate batches counts once."]
    if has_unverified:
        limitations.append("Preparation-only or unknown SQL in these requests is not counted as executions.")
    limitations.extend(
        [
            "JDBC row counts, when known, do not establish how many entities or response items a query produced.",
            (
                "SQL text in findings is named as a statement shape because secret-looking names can mask "
                "the rest of a sentence."
            ),
            _total_time_text(total, known),
        ]
    )
    if under_floor:
        limitations.append(UNDER_DEFAULT_FLOOR)
    if transactions_dropped:  # BootUI v2.4.0 RepeatedSelects.java:262 / v2.6.0:290-291
        limitations.append("Transaction events were dropped, so whether repeats ran inside one is unknown.")
    return limitations


def _finding_row(run: list[_RepeatRow]) -> list[str]:
    unknown_time = any(r[1] < 0 for r in run)
    duration_text = "unknown" if unknown_time else millis(sum(max(0, r[1]) for r in run))
    in_transaction = run[0][4]
    for row in run[1:]:
        in_transaction = _merge_label(in_transaction, row[4])
    return [
        run[0][0],
        str(len(run)),
        duration_text,
        primary_call_site([row[2] for row in run]),
        "unknown",
        in_transaction,
    ]


def _finding(
    route: str,
    fingerprint: str,
    rows: list[_RepeatRow],
    eligible: int,
    unverified_requests: set[str],
    transactions_dropped: bool,
) -> Finding:
    by_request: dict[str, list[_RepeatRow]] = {}
    for row in rows:
        by_request.setdefault(row[0], []).append(row)
    runs = sorted(by_request.values(), key=len, reverse=True)
    sufficient = len(runs) >= MIN_REQUESTS
    shape = rows[0][3]
    has_unverified = any(run[0][0] in unverified_requests for run in runs)
    return Finding(
        key=f"{route}:{fingerprint}",
        subject=route,
        sufficient=sufficient,
        sentence=_sentence(route, shape, runs, eligible, sufficient),
        eligible=eligible,
        affected=len(runs),
        what_to_check=WHAT_TO_CHECK,
        exemplar_request_ids=[run[0][0] for run in runs[:3]],
        columns=COLUMNS,
        rows=[_finding_row(run) for run in runs],
        limitations=_limitations(rows, runs, sufficient, has_unverified, transactions_dropped),
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    transactions_available = snapshot.available("transaction")
    transactions_dropped = transactions_available and snapshot.dropped("transaction") > 0
    transactions_placeable = transactions_available and not transactions_dropped
    all_requests = project_requests(snapshot, "sql", "connection", "transaction")
    unverified = sum(1 for request in all_requests for event in request.children["sql"] if _unverified(event))
    eligible_requests = [request for request in all_requests if _sql_execution_eligible(request, snapshot)]
    uncounted = len(all_requests) - len(eligible_requests)
    groups, route_counts, unverified_requests, unread = _group_repeats(eligible_requests, transactions_placeable)
    findings = [
        _finding(route, fingerprint, rows, route_counts[route], unverified_requests, transactions_dropped)
        for (route, fingerprint), rows in groups.items()
    ]
    limitations: list[str] = []
    if uncounted > 0:
        limitations.append(
            f"{uncounted} requests or executions had no observed SQL execution or zero-statement connection in a "
            "qualified execution-only feeder scope; preparation and unknown SQL do not prove execution absence."
        )
    if unverified > 0:
        limitations.append(f"{unverified} preparation or unknown SQL events are not execution evidence.")
    if unread > 0:
        limitations.append(
            f"{counted(unread, 'statement')} contained a mask marker or unsupported-database placeholder, used a set "
            "operation, or was truncated, so it is not counted."
        )
    return Evaluation(len(eligible_requests), findings, " ".join(limitations) or None)
