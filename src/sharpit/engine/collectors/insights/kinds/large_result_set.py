"""``large-result-set``: BootUI ``E/insights/LargeResultSet.java`` (v2.8.0).

A SELECT that returned 500 rows or more, or an unlimited one that returned 100 or more on a table the same request
already read one page of. A statement whose row count is unknown is counted in the reason, never read as zero rows.

Deviations (see ``docs/reference/matrix-updates/0.13.0-large-result-set.tsv``):
- the row limit is read from the masked text when the report is read, not from the statement at capture: a statement
  that holds a masked value may have lost its limit with it, so nothing is said about its limit;
- a limit inside a subquery or CTE leaves it unknown whether the read was bounded: it is never called unlimited;
- a limited result of 0 or 1 row is no page, because masking hides the literal of ``LIMIT 1``;
- a read whose outer ``WHERE`` starts with its first selected columns ``IN`` a list of values, with no ``OR`` beside it,
  is no companion scan: ``selectinload`` writes that shape. A read the application wrote in that shape is not compared
  either. ``selectin_polymorphic``, a quoted key column and a key cast with ``CAST`` inside the list still are;
- a row count is what the driver returned, whether or not the application read every row;
- sharpit writes no ``PREPARATION`` event, so that branch and its reason are absent.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise

from sharpit.engine.capture.request_journal.sql_tables import sql_tables
from sharpit.engine.capture.sqltrace import category_of
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.listing import ON_REQUEST
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import (
    CACHED_TEXTS,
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
from sharpit.engine.sqltext import MASK, RowLimitFacts, row_limit_facts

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
MIN_PAGED_COMPANION_ROWS = 2
MAX_PAGED_COMPANION_ROWS = 100
COMPANION_SCAN_MULTIPLIER = 5
COLUMNS = ["Request", "Max rows", "Executions", "Time (ms)", "Call site"]
LIMITATIONS = [
    "Counts the rows the database driver returned, also when the application read only some of them; SQL joins can "
    "multiply rows relative to ORM entities or HTTP response items.",
    "Streamed results, and drivers whose row count sharpit does not record, are not counted here.",
    "The statement is read as masked: a row limit that masking removed from its text is not seen.",
]


# shortcut: past CACHED_TEXTS texts every report analyses them again, tie the caches to the journal if that shows
_LIMIT_WORD = re.compile(r"\b(?:limit|fetch|top)\b", re.IGNORECASE)
_SUBQUERY_HEAD = re.compile(r"^\s*\(*\s*(?:select|with)\b", re.IGNORECASE)


def _skip_string(sql: str, index: int) -> int:
    index += 1
    while index < len(sql):
        if sql[index] == "'":
            if index + 1 < len(sql) and sql[index + 1] == "'":
                index += 2
                continue
            return index + 1
        index += 1
    return index


def _subqueries(sql: str) -> Iterator[str]:
    """Each balanced parenthesized subquery or CTE body in ``sql``."""
    opens: list[int] = []
    index = 0
    while index < len(sql):
        ch = sql[index]
        if ch == "'":
            index = _skip_string(sql, index)
            continue
        if ch == "(":
            opens.append(index)
        elif ch == ")" and opens:
            inner = sql[opens.pop() + 1 : index]
            if _SUBQUERY_HEAD.match(inner):
                yield inner
        index += 1


def _has_nested_limit(sql: str) -> bool:
    """Whether a subquery or CTE inside ``sql`` holds a row-limit clause (or an unreadable query block)."""
    if "(" not in sql or not _LIMIT_WORD.search(sql):
        return False
    for inner in _subqueries(sql):
        if _LIMIT_WORD.search(inner):
            facts = _analysis(inner)
            if not facts.complete or facts.row_limit:
                return True
    return False


@functools.lru_cache(maxsize=CACHED_TEXTS)
def _analysis(sql: str) -> RowLimitFacts:
    """The full read of ``sql``, about a millisecond per text: asked only when the answer can change a finding."""
    return row_limit_facts(sql)


@functools.lru_cache(maxsize=CACHED_TEXTS)
def _tables(sql: str) -> tuple[str, ...]:
    return tuple(sql_tables(MASKED_READ.sub(" ", sql)))


_ref = functools.lru_cache(maxsize=CACHED_TEXTS)(statement_ref)


def _is_select(sql: str) -> bool:
    """Whether ``sql`` reads rows. ``WITH`` needs the full read: ``WITH ... UPDATE`` counts the rows it wrote."""
    if category_of(sql) != "SELECT":
        return False
    if read_statement(sql).is_select:
        return True
    analysis = _analysis(sql)
    return analysis.complete and analysis.select


def _limited(sql: str) -> bool | None:
    """Whether the statement limits its rows, or None when its text does not say."""
    if MASK in sql or not (analysis := _analysis(sql)).complete:
        return None
    if analysis.row_limit:
        return True
    return None if _has_nested_limit(sql) else False  # a limit in a subquery may bound the whole read


@dataclass
class _Run:
    """One statement's executions in one request."""

    request_id: str
    sql: str
    fingerprint: str
    executions: int = 0
    max_rows: int = 0
    total_rows: int = 0
    nanos: int = 0
    sites: list[str] = field(default_factory=list[str])
    fewest_page_rows: int | None = None  # the fewest rows of an execution that is the size of a page
    page_rows: int | None = None  # the bounded page beside it, when it is that page's unlimited companion

    def add(self, event: dict[str, object], rows: int) -> None:
        self.executions += 1
        self.max_rows = max(self.max_rows, rows)
        self.total_rows += rows
        if MIN_PAGED_COMPANION_ROWS <= rows <= MAX_PAGED_COMPANION_ROWS:
            self.fewest_page_rows = min(rows, self.fewest_page_rows or rows)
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
    unknown = 0
    for event in request.children["sql"]:
        sql = event.get("sql")
        if event.get("provenance") != "EXECUTION" or event.get("failed") is True or not isinstance(sql, str):
            continue
        if not _is_select(sql):
            continue
        if (rows := count(event.get("rowCount"))) is None:
            unknown += 1
            continue
        fingerprint = read_statement(sql).fingerprint
        runs.setdefault(fingerprint, _Run(request.request_id, sql, fingerprint)).add(event, rows)
    scans = [r for r in runs.values() if r.max_rows >= MIN_COMPANION_SCAN_ROWS]
    if scans:
        pages = _pages(runs.values())
        for run in scans:
            run.page_rows = _companion_page(run, pages)
    return list(runs.values()), unknown


def _pages(runs: Iterable[_Run]) -> dict[str, int]:
    """Each table a bounded page was read from, with the fewest rows such a page returned."""
    pages: dict[str, int] = {}
    for run in runs:
        if (rows := run.fewest_page_rows) is not None and _LIMIT_WORD.search(run.sql) and _limited(run.sql):
            pages.update({table: min(rows, pages.get(table, rows)) for table in _tables(run.sql)})
    return pages


def _companion_page(run: _Run, pages: dict[str, int]) -> int | None:
    """The rows of the smallest bounded page on a table ``run`` read far more of without a limit, else None."""
    smallest = min((pages[table] for table in _tables(run.sql) if table in pages), default=None)
    if smallest is None or run.max_rows < max(MIN_COMPANION_SCAN_ROWS, COMPANION_SCAN_MULTIPLIER * smallest):
        return None
    if _limited(run.sql) is not False:
        return None
    analysis = _analysis(run.sql)
    return None if analysis.constant_or_aggregate_projection or analysis.reads_by_keys else smallest


def _sentence(route: str, group: _Group, worst: _Run, eligible: int) -> str:
    noun = unit(route)
    text = f"`{route}` fetched up to {worst.max_rows} rows from {_ref(worst.sql)}"
    if worst.executions > 1:
        text += f" ({worst.total_rows} rows across {worst.executions} executions)"
    if worst.page_rows is not None:
        text += f" alongside a bounded {worst.page_rows}-row page query on the same table"
    elif _limited(worst.sql) is False:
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
    elif _limited(worst.sql) is False:
        # last in the text: a call site that looks like a secret hides everything after it
        site = f" Call site: `{worst.call_site}`" if worst.call_site else ""
        first = (
            "Check whether the caller needs every row at once or should paginate with `limit()` and select only the "
            f"required columns.{site}"
        )
    else:
        first = (
            f"Check whether a join is multiplying rows on {_ref(worst.sql)} or whether the page size can "
            "be bounded tighter."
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
            group = groups.setdefault(run.fingerprint, _Group())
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
        "not judged: sharpit records one for psycopg 3, asyncpg and PyMySQL results that are not streamed."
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
