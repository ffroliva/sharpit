"""``large-result-set``: BootUI ``E/insights/LargeResultSet.java`` (v2.8.0).

A SELECT that returned 500 rows or more, or an unlimited one that returned 100 or more on a table the same request
already read one page of. A statement whose row count is unknown is counted in the reason, never read as zero rows.

Deviations (see ``docs/reference/matrix-updates/0.13.0-large-result-set.tsv``):
- the row limit is read from the masked text when the report is read, not from the statement at capture: a statement
  that holds a masked value may have lost its limit with it, so nothing is said about its limit;
- a row count is what the driver returned, whether or not the application read every row;
- sharpit writes no ``PREPARATION`` event, so that branch and its reason are absent.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import pairwise

from sharpit.engine.capture.request_journal.sql_tables import sql_tables
from sharpit.engine.capture.sqltrace import category_of
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.listing import ON_REQUEST
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import (
    MASKED_READ,
    event_call_site,
    event_duration,
    read_statement,
)
from sharpit.engine.collectors.insights.text import (
    counted,
    millis,
    primary_call_site,
    stable_hash,
    statement_ref,
    unit,
)
from sharpit.engine.sqltext import MASK, row_limit_facts

KIND = "large-result-set"
TITLE = "Large SQL result sets"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_REQUESTS = 2
MIN_LARGE_ROWS = 500
HIGH_SINGLE_REQUEST_ROWS = 2_000
MIN_COMPANION_SCAN_ROWS = 100
MAX_PAGED_COMPANION_ROWS = 100
COMPANION_SCAN_MULTIPLIER = 5
COLUMNS = ["Request", "Max rows", "Executions", "Time (ms)", "Call site"]
LIMITATIONS = [
    "Counts the rows the database driver returned, also when the application read only some of them; SQL joins can "
    "multiply rows relative to ORM entities or HTTP response items.",
    "Streamed results, and drivers whose row count sharpit does not record, are not counted here.",
    "The statement is read as masked: a row limit that masking removed from its text is not seen.",
]


@dataclass(frozen=True, slots=True)
class _Select:
    fingerprint: str
    ref: str
    limited: bool | None  # None: its text does not say
    fixed_projection: bool
    tables: tuple[str, ...]


@functools.lru_cache(maxsize=1024)
def _read_select(sql: str) -> _Select | None:
    """``sql`` read once per text, or None when it is no SELECT: ``WITH ... UPDATE`` counts the rows it wrote."""
    if category_of(sql) != "SELECT":
        return None
    statement, analysis = read_statement(sql), row_limit_facts(sql)
    if not (analysis.select if analysis.complete else statement.is_select):
        return None
    return _Select(
        statement.fingerprint,
        statement_ref(sql),
        analysis.row_limit if analysis.complete and MASK not in sql else None,
        analysis.constant_or_aggregate_projection,
        tuple(sql_tables(MASKED_READ.sub(" ", sql))),
    )


@dataclass
class _Run:
    """One statement's executions in one request."""

    request_id: str
    select: _Select
    executions: int = 0
    max_rows: int = 0
    total_rows: int = 0
    nanos: int = 0
    sites: list[str] = field(default_factory=list[str])
    page_rows: int | None = None  # the bounded page beside it, when it is that page's unlimited companion

    def add(self, event: dict[str, object], rows: int) -> None:
        self.executions += 1
        self.max_rows = max(self.max_rows, rows)
        self.total_rows += rows
        self.nanos += max(0, event_duration(event))
        if site := event_call_site(event):
            self.sites.append(site)

    @property
    def call_site(self) -> str:
        return primary_call_site(self.sites)


@dataclass
class _Group:
    """One statement on one route: the most rows it returned in each request, and the runs to report."""

    seen: list[int] = field(default_factory=list[int])
    flagged: list[_Run] = field(default_factory=list[_Run])

    @property
    def grew(self) -> bool:
        first, last = self.seen[0], self.seen[-1]
        return (
            len(self.seen) >= 3
            and all(a <= b for a, b in pairwise(self.seen))
            and first >= MIN_COMPANION_SCAN_ROWS
            and last >= max(MIN_LARGE_ROWS, 2 * first)
        )


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "result sets cannot be placed in a request")


def _request_runs(request: Request) -> tuple[list[_Run], int]:
    """The request's SELECTs with a known row count, by statement, and how many had none."""
    runs: dict[str, _Run] = {}
    pages: dict[str, int] = {}  # table -> the fewest rows a bounded page of it returned
    unknown = 0
    for event in request.children["sql"]:
        sql = event.get("sql")
        if event.get("provenance") != "EXECUTION" or event.get("failed") is True or not isinstance(sql, str):
            continue
        if (select := _read_select(sql)) is None:
            continue
        if (rows := count(event.get("rowCount"))) is None:
            unknown += 1
            continue
        runs.setdefault(select.fingerprint, _Run(request.request_id, select)).add(event, rows)
        if select.limited and rows <= MAX_PAGED_COMPANION_ROWS:
            pages.update({table: min(rows, pages.get(table, rows)) for table in select.tables})
    for run in runs.values():
        run.page_rows = _companion_page(run, pages)
    return list(runs.values()), unknown


def _companion_page(run: _Run, pages: dict[str, int]) -> int | None:
    """The rows of the smallest bounded page on a table ``run`` read far more of without a limit, else None."""
    if run.select.limited is not False or run.select.fixed_projection:
        return None
    smallest = min((pages[table] for table in run.select.tables if table in pages), default=None)
    if smallest is None:
        return None
    threshold = max(MIN_COMPANION_SCAN_ROWS, COMPANION_SCAN_MULTIPLIER * smallest)
    return smallest if run.max_rows >= threshold else None


def _sentence(route: str, group: _Group, worst: _Run, eligible: int) -> str:
    noun = unit(route)
    text = f"`{route}` fetched up to {worst.max_rows} rows from {worst.select.ref}"
    if worst.executions > 1:
        text += f" ({worst.total_rows} rows across {worst.executions} executions)"
    if worst.page_rows is not None:
        text += f" alongside a bounded {worst.page_rows}-row page query on the same table"
    elif worst.select.limited is False:
        text += " without a row limit"
    text += f" in {len(group.flagged)} of {counted(eligible, noun)}"
    if group.grew:
        text += f", growing from {group.seen[0]} to {group.seen[-1]} rows across this run"
    if len(group.flagged) >= MIN_REQUESTS:
        return text + "."
    return f"{text} ({MIN_REQUESTS} {noun}s needed to establish a recurring pattern)."


def _what_to_check(group: _Group, worst: _Run) -> list[str]:
    if any(run.page_rows is not None for run in group.flagged):
        first = (
            "This request already fetched a bounded page on the same table: replace the unbounded companion query with "
            "a SQL aggregate (`COUNT`, `SUM`) or a projection limited to the page."
        )
    elif worst.select.limited is False:
        # last in the text: a call site that looks like a secret hides everything after it
        site = f" Call site: `{worst.call_site}`" if worst.call_site else ""
        first = (
            "Check whether the caller needs every row at once or should paginate with `limit()` and select only the "
            f"required columns.{site}"
        )
    else:
        first = (
            f"Check whether a join is multiplying rows on {worst.select.ref} or whether the page size can be bounded "
            "tighter."
        )
    return [
        first,
        "Verify against the response payload: the count is the rows the driver returned, not deduplicated ORM entities "
        "or serialized JSON items.",
    ]


def _finding(route: str, fingerprint: str, group: _Group, eligible: int) -> Finding:
    group.flagged.sort(key=lambda run: (-run.max_rows, -run.total_rows))
    worst = group.flagged[0]
    sufficient = len(group.flagged) >= MIN_REQUESTS
    return Finding(
        key=f"{route}:{stable_hash(fingerprint)}", subject=route, sufficient=sufficient,
        sentence=_sentence(route, group, worst, eligible), eligible=eligible, affected=len(group.flagged),
        what_to_check=_what_to_check(group, worst), exemplar_request_ids=[r.request_id for r in group.flagged[:3]],
        columns=COLUMNS,
        rows=[
            [r.request_id, str(r.max_rows), str(r.executions), millis(r.nanos), r.call_site] for r in group.flagged
        ],
        limitations=list(LIMITATIONS),
        unlisted=None if sufficient or worst.max_rows >= HIGH_SINGLE_REQUEST_ROWS else ON_REQUEST,
    )  # fmt: skip


def _route_findings(route: str, requests: Iterable[Request]) -> tuple[int, list[Finding], int]:
    groups: dict[str, _Group] = {}
    eligible = unknown = 0
    for request in requests:
        runs, uncounted = _request_runs(request)
        unknown += uncounted
        eligible += bool(runs)
        for run in runs:
            group = groups.setdefault(run.select.fingerprint, _Group())
            group.seen.append(run.max_rows)
            if run.max_rows >= MIN_LARGE_ROWS or run.page_rows is not None:
                group.flagged.append(run)
    findings = [_finding(route, key, group, eligible) for key, group in groups.items() if group.flagged]
    return eligible, findings, unknown


def _unknown_reason(unknown: int) -> str | None:
    if not unknown:
        return None
    return (
        f"{counted(unknown, 'executed SELECT statement')} had no exact row count and {'is' if unknown == 1 else 'are'} "
        "not judged: sharpit records one for psycopg, asyncpg and PyMySQL results that are not streamed."
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, "sql"):
        by_route.setdefault(request.route, []).append(request)
    routes = [_route_findings(route, requests) for route, requests in by_route.items()]
    return Evaluation(
        sum(eligible for eligible, _, _ in routes),
        [finding for _, findings, _ in routes for finding in findings],
        _unknown_reason(sum(unknown for _, _, unknown in routes)),
    )
