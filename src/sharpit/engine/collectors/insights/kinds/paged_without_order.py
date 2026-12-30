"""``paged-without-order``: BootUI ``E/insights/PagedWithoutOrder.java`` evaluate (58-90), finding (120-165), Group and
Tally (168-225).

The kind is not applicable (``IMPLEMENTED = False``): computing the row-limit verdict at capture exceeds the
SQL listener's overhead budget (``docs/decisions/sql-row-limit-facts.md``), so no snapshot reads as checked
and clean. ``evaluate_requests`` reads the verdict from the ``sql`` event's ``rowLimits`` key, which no code
writes.

Deviations (see ``docs/reference/matrix-updates/0.11.0-insights.tsv``):
- the row-limit verdict is read from the ``sql`` event's ``rowLimits`` key, a closed-set code and never statement text,
  from the statement before masking; the masked ``sql`` text is used only for the fingerprint and the Statement
  column.
- only ``EXECUTION`` provenance is counted: sharpit writes no ``PREPARATION``, so the prepared branch and its reason
  clause are absent.
- the advice names SQLAlchemy's ``order_by`` in place of Spring Data's ``Pageable``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sharpit.engine.capture.journal import display_shape
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, stable_hash, statement_text, unit
from sharpit.engine.sqltext import UNREADABLE_REASONS

KIND = "paged-without-order"
TITLE = "Paged without ORDER BY"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False  # nothing writes ``rowLimits``: see the reason below

NOT_APPLICABLE_REASON = (
    "Reading a statement's row limit and ordering exceeds the Python SQL listener's overhead budget at "
    "capture, and reading it from the masked text reports statements that BootUI does not report."
)  # deviation: kind:paged-without-order

MIN_REQUESTS = 2  # requests that must run a statement before it is reported rather than shown as insufficient
WHAT_TO_CHECK = [
    "Add a deterministic `ORDER BY`, with a unique key last, to paged queries; with SQLAlchemy, add `order_by()` "
    "with a unique column last before `limit()` and `offset()`.",
    "If the rows are meant to be arbitrary, such as a sample, this is expected.",
]
LIMITATIONS = [
    "A statement that limits its rows over an equality-only filter, such as `where a = ? and b = ? limit ?`, is "
    "read as a key lookup and not reported, which includes the first page of a pageable query filtered only by "
    "equalities.",
    "Statements that are truncated, or that this check cannot read, are left out; Oracle `ROWNUM` wrappers are not "
    "read.",
    "The rows may be intentionally arbitrary: verify against the query before changing it.",
    "The statement is shown as masked: a sensitive predicate may hide part of it.",
]
COLUMNS = ["Request", "Executions", "Call site", "Statement"]


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "paged statements cannot be placed in a request")


@dataclass
class _Run:
    request_id: str
    executions: int = 0
    call_site: str = ""

    def add(self, site: object) -> None:
        self.executions += 1
        if not self.call_site and isinstance(site, str):
            self.call_site = site


@dataclass
class _Group:
    statement: str
    runs: list[_Run] = field(default_factory=list[_Run])


@dataclass
class _Tally:
    unreadable: int = 0
    first_reason: str = ""
    set_operations: int = 0

    def reason(self) -> str | None:
        parts: list[str] = []
        if self.unreadable:
            parts.append(
                f"{counted(self.unreadable, 'SELECT')} could not be read and "
                f"{'is' if self.unreadable == 1 else 'are'} not counted, the first because: {self.first_reason}"
            )
        if self.set_operations:
            parts.append(
                f"{counted(self.set_operations, 'statement')} with a UNION, INTERSECT, or EXCEPT "
                f"{'is' if self.set_operations == 1 else 'are'} not read."
            )
        return " ".join(parts) or None


def _candidate(verdict: object, tally: _Tally) -> bool:
    """Whether the capture-time verdict names a candidate, counting what is left out in ``tally``."""
    if isinstance(verdict, str) and verdict.startswith("unreadable:"):
        if not tally.unreadable:
            tally.first_reason = UNREADABLE_REASONS.get(verdict, UNREADABLE_REASONS["unreadable:error"])
        tally.unreadable += 1
    elif verdict == "set-operation":
        tally.set_operations += 1
    return verdict == "paged"


def _finding(route: str, fingerprint: str, group: _Group, eligible: int) -> Finding:
    sufficient = len(group.runs) >= MIN_REQUESTS
    executions = sum(run.executions for run in group.runs)
    noun = unit(route)
    sentence = (
        f"`{route}` ran a statement that limits rows without an `ORDER BY`, {counted(executions, 'time')} in "
        f"{counted(len(group.runs), noun)}."
        if sufficient
        else f"`{route}`: {len(group.runs)} of {MIN_REQUESTS} {noun}s needed to report a statement that limits rows "
        "without an `ORDER BY`."
    )
    runs = sorted(group.runs, key=lambda run: -run.executions)
    return Finding(
        key=f"{route}:{stable_hash(fingerprint)}", subject=route, sufficient=sufficient, sentence=sentence,
        eligible=eligible, affected=len(runs), what_to_check=list(WHAT_TO_CHECK),
        exemplar_request_ids=[run.request_id for run in runs[:3]], columns=COLUMNS,
        rows=[[run.request_id, str(run.executions), run.call_site, group.statement] for run in runs],
        limitations=list(LIMITATIONS),
    )  # fmt: skip


def _groups(requests: Sequence[Request], tally: _Tally) -> dict[str, _Group]:
    groups: dict[str, _Group] = {}
    for request in requests:
        runs: dict[str, _Run] = {}
        for event in request.children["sql"]:
            text = event.get("sql")
            if event.get("provenance") != "EXECUTION" or event.get("failed") is True or not isinstance(text, str):
                continue
            if not _candidate(event.get("rowLimits"), tally):
                continue
            fingerprint = display_shape(text)
            groups.setdefault(fingerprint, _Group(statement_text(text)))
            runs.setdefault(fingerprint, _Run(request.request_id)).add(text_or_none(event.get("callSite")))
        for fingerprint, run in runs.items():
            groups[fingerprint].runs.append(run)
    return groups


def evaluate(snapshot: Snapshot) -> Evaluation:
    return evaluate_requests(project_requests(snapshot, "sql"))


def evaluate_requests(requests: Sequence[Request]) -> Evaluation:
    by_route: dict[str, list[Request]] = {}
    for request in requests:
        by_route.setdefault(request.route, []).append(request)
    tally = _Tally()
    findings = [
        _finding(route, fingerprint, group, len(route_requests))
        for route, route_requests in by_route.items()
        for fingerprint, group in _groups(route_requests, tally).items()
    ]
    return Evaluation(len(requests), findings, tally.reason())
