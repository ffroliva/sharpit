"""``repeated-selects``: BootUI ``E/insights/RepeatedSelects.java``.

The finding names a statement shape because SQL names and values can trigger the free-text masker.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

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
    unit,
)
from sharpit.engine.collectors.insights.transaction_windows import NO_TRANSACTIONS, TransactionWindows
from sharpit.engine.sqltext import MASK

KIND = "repeated-selects"
TITLE = "Repeated SELECTs"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset({"transaction"})
IMPLEMENTED = True

MIN_REPEATS = 5
MIN_COSTLY_REPEATS = 3
DEFAULT_LIST_FLOOR_NANOS = 50_000_000
COLUMNS = ["Request", "Executions", "Time (ms)", "Call site", "Phase", "In transaction"]


@dataclass
class _Repeat:
    request_id: str
    shape: str
    preceded: bool
    executions: int = 0
    nanos: int = 0
    unknown_time: bool = False
    measured: bool = False
    sites: list[str] = field(default_factory=list[str])
    in_transaction: str = ""

    def add(self, duration: int, call_site: str, in_tx: str, preceded: bool) -> None:
        self.executions += 1
        if duration < 0:
            self.unknown_time = True
        else:
            if not self.unknown_time:
                self.nanos += duration
            if duration > 0:
                self.measured = True
        self.sites.append(call_site)
        self.in_transaction = in_tx if not self.in_transaction else _merge_label(self.in_transaction, in_tx)
        self.preceded = self.preceded or preceded

    @property
    def call_site(self) -> str:
        return primary_call_site(self.sites)

    @property
    def max_same_site_executions(self) -> int:
        non_empty = [site for site in self.sites if site]
        if not non_empty:
            return 0
        return Counter(non_empty).most_common(1)[0][1]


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
    counts: dict[str, _Repeat],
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
    if stmt.is_select:
        preceded = stmt.fingerprint != first
        repeat = counts.get(stmt.fingerprint)
        if repeat is None:
            repeat = _Repeat(request_id=request_id, shape=stmt.normalized, preceded=preceded)
            counts[stmt.fingerprint] = repeat
        repeat.add(event_duration(event), event_call_site(event), _transaction_label(event, windows), preceded)
    return first, 0


def _request_repeats(request: Request, windows: TransactionWindows | None) -> tuple[dict[str, _Repeat], int]:
    first: str | None = None
    counts: dict[str, _Repeat] = {}
    unread = 0
    events = request.children["sql"]
    if len(events) > 1:
        events = sorted(events, key=event_start)
    for event in events:
        if event.get("provenance") == "EXECUTION":
            first, unread_event = _record_repeat(event, request.request_id, counts, first, windows)
            unread += unread_event
    qualified = {
        fingerprint: repeat
        for fingerprint, repeat in counts.items()
        if repeat.executions >= MIN_COSTLY_REPEATS
        and (repeat.preceded or repeat.max_same_site_executions >= MIN_COSTLY_REPEATS)
    }
    return qualified, unread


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
    windows: Mapping[str, TransactionWindows] | None,
) -> tuple[dict[tuple[str, str], list[_Repeat]], dict[str, int], set[str], int]:
    groups: dict[tuple[str, str], list[_Repeat]] = {}
    route_counts: dict[str, int] = {}
    unverified_requests: set[str] = set()
    unread = 0
    for request in requests:
        route_counts[request.route] = route_counts.get(request.route, 0) + 1
        if any(_unverified(event) for event in request.children["sql"]):
            unverified_requests.add(request.request_id)
        counts, skipped = _request_repeats(
            request, None if windows is None else windows.get(request.request_id, NO_TRANSACTIONS)
        )
        unread += skipped
        for fingerprint, repeat in counts.items():
            groups.setdefault((request.route, fingerprint), []).append(repeat)
    return groups, route_counts, unverified_requests, unread


def _sentence(
    route: str,
    shape: str,
    repeats: list[_Repeat],
    eligible: int,
    *,
    sufficient: bool,
    preceded: int,
    mixed: bool,
    floor: int,
) -> str:
    first_event_shape = f"`{shape}`" if MASK not in shape else "a repeated SELECT statement shape"
    if mixed:
        context_phrase = ""
    elif preceded > 0:
        context_phrase = " after another statement"
    else:
        context_phrase = " without a preceding SQL query"
    split = f" ({preceded} with a preceding statement, {len(repeats) - preceded} without)" if mixed else ""
    unit_name = unit(route)
    if sufficient:
        return (
            f"`{route}` ran {first_event_shape} {floor} or more times{context_phrase} in "
            f"{len(repeats)} of {counted(eligible, unit_name)}{split}, up to {repeats[0].executions} times in one."
        )
    return (
        f"`{route}`: {len(repeats)} of {MIN_REQUESTS} {unit_name}s needed to report {first_event_shape} "
        f"repeated {floor} or more times{split}."
    )


def _what_to_check(preceded: int, mixed: bool, top_call_site: str) -> list[str]:
    if mixed:
        return [
            "For rows with a preceding statement, check whether each repeat loads children of one result "
            "(a possible N+1).",
            "For standalone loops, check whether the caller can batch the lookups into one `WHERE ... IN (...)` query.",
        ]
    if preceded > 0:
        return [
            "Open an exemplar request in Live Activity and check whether each repeat loads the children "
            "of one row the first statement returned (a possible N+1), or runs independent lookups.",
            "If it does, load them with one statement, such as a join or an IN list, in SQL Trace's call site.",
        ]
    # last in the text: a call site that looks like a secret hides everything after it
    call_site = f" Call site: `{top_call_site}`" if top_call_site else ""
    return [
        "No parent SQL query ran first, so this is a standalone query loop rather than a parent-query N+1; "
        "check whether the caller loops over request items or IDs and can batch into one "
        f"`WHERE ... IN (...)` query, such as `Model.id.in_(ids)`.{call_site}",
        "Open an exemplar request in Live Activity to verify whether the repeated reads use distinct "
        "keys or re-read the same row within one request.",
    ]


def _limitations(
    repeats: list[_Repeat],
    sufficient: bool,
    has_unverified: bool,
    transactions_dropped: bool,
) -> list[str]:
    unknown_time = any(r.unknown_time for r in repeats)
    measured = any(r.measured for r in repeats)
    total = sum(r.nanos for r in repeats)
    most = repeats[0].executions
    limitations = ["Counts statements the request ran; a statement run with `executemany` counts once."]
    if has_unverified:
        limitations.append("Preparation-only or unknown SQL in these requests is not counted as executions.")
    limitations.extend(
        [
            "DBAPI row counts, when known, do not establish how many entities or response items a query produced.",
            (
                "SQL text in findings is named as a statement shape because secret-looking names can mask "
                "the rest of a sentence."
            ),
        ]
    )
    if unknown_time:
        limitations.append("Total repeat time is unknown.")
    elif not measured:
        limitations.append("Total repeat time is unmeasured: every execution was recorded as 0.")
    else:
        limitations.append(f"Total repeat time is {millis(total)} ms, summed across affected requests.")
        if not sufficient and total < DEFAULT_LIST_FLOOR_NANOS and most < HIGH_REPEAT_KEEP:
            limitations.append(UNDER_DEFAULT_FLOOR)
    if transactions_dropped:
        limitations.append("Transaction events were dropped, so whether repeats ran inside one is unknown.")
    return limitations


def _finding_row(repeat: _Repeat, *, mixed: bool) -> list[str]:
    row = [
        repeat.request_id,
        str(repeat.executions),
        "unknown" if repeat.unknown_time else millis(repeat.nanos),
        repeat.call_site,
        "unknown",
        repeat.in_transaction,
    ]
    if mixed:
        row.append("yes" if repeat.preceded else "no")
    return row


def _finding(
    route: str,
    fingerprint: str,
    repeats: list[_Repeat],
    eligible: int,
    unverified_requests: set[str],
    transactions_dropped: bool,
    *,
    costly_few_repeats: bool,
) -> Finding:
    ordered = sorted(repeats, key=lambda r: r.executions, reverse=True)
    sufficient = len(ordered) >= MIN_REQUESTS
    preceded = sum(1 for r in ordered if r.preceded)
    mixed = 0 < preceded < len(ordered)
    floor = MIN_COSTLY_REPEATS if costly_few_repeats else MIN_REPEATS
    has_unverified = any(r.request_id in unverified_requests for r in ordered)
    columns = [*COLUMNS, "Preceding statement"] if mixed else list(COLUMNS)
    return Finding(
        key=f"{route}:{fingerprint}",
        subject=route,
        sufficient=sufficient,
        sentence=_sentence(
            route,
            ordered[0].shape,
            ordered,
            eligible,
            sufficient=sufficient,
            preceded=preceded,
            mixed=mixed,
            floor=floor,
        ),
        eligible=eligible,
        affected=len(ordered),
        what_to_check=_what_to_check(preceded, mixed, ordered[0].call_site),
        exemplar_request_ids=[r.request_id for r in ordered[:3]],
        columns=columns,
        rows=[_finding_row(r, mixed=mixed) for r in ordered],
        limitations=_limitations(ordered, sufficient, has_unverified, transactions_dropped),
    )


def _candidate_finding(
    route: str,
    fingerprint: str,
    candidates: list[_Repeat],
    eligible: int,
    unverified_requests: set[str],
    transactions_dropped: bool,
) -> Finding | None:
    standard = [r for r in candidates if r.executions >= MIN_REPEATS]
    if len(standard) >= MIN_REQUESTS:
        return _finding(
            route, fingerprint, standard, eligible, unverified_requests, transactions_dropped, costly_few_repeats=False
        )
    all_measured = all(not r.unknown_time and r.measured for r in candidates)
    if (
        all_measured
        and len(candidates) >= MIN_REQUESTS
        and sum(r.nanos for r in candidates) >= DEFAULT_LIST_FLOOR_NANOS
    ):
        return _finding(
            route, fingerprint, candidates, eligible, unverified_requests, transactions_dropped, costly_few_repeats=True
        )
    if standard:
        return _finding(
            route, fingerprint, standard, eligible, unverified_requests, transactions_dropped, costly_few_repeats=False
        )
    return None


def evaluate(snapshot: Snapshot) -> Evaluation:
    transactions_available = snapshot.available("transaction")
    transactions_dropped = transactions_available and snapshot.dropped("transaction") > 0
    transactions_placeable = transactions_available and not transactions_dropped
    all_requests = project_requests(snapshot, "sql", "connection", "transaction")
    unverified = sum(1 for request in all_requests for event in request.children["sql"] if _unverified(event))
    eligible_requests = [request for request in all_requests if _sql_execution_eligible(request, snapshot)]
    uncounted = len(all_requests) - len(eligible_requests)
    groups, route_counts, unverified_requests, unread = _group_repeats(
        eligible_requests, snapshot.transaction_windows if transactions_placeable else None
    )
    findings = [
        finding
        for (route, fingerprint), candidates in groups.items()
        if (
            finding := _candidate_finding(
                route, fingerprint, candidates, route_counts[route], unverified_requests, transactions_dropped
            )
        )
        is not None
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
