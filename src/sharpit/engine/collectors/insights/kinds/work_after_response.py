"""``work-after-response``: BootUI ``E/insights/WorkAfterResponse.java`` adapted for FastAPI and Python.

Observes recorded work that ran after the last response body byte (``responseEndedAt`` on the ``http`` journal event):
FastAPI ``BackgroundTasks``, ``yield`` dependency exits, and detached tasks (``asyncio.create_task`` / threads) that
carry the request id through Python's ``ContextVar``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sharpit.engine.capture.journal_events import monotonic_ns, response_ended_at, text_or_none
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement
from sharpit.engine.collectors.insights.text import counted, millis, simple_name

KIND = "work-after-response"
TITLE = "Work after the response"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"http"})
EVIDENCE_SOURCES = ("sql", "transaction", "exception", "mail", "ai", "rest-client", "messaging")
OPTIONAL_READS: frozenset[str] = frozenset(EVIDENCE_SOURCES)
IMPLEMENTED = True

MIN_REQUESTS = 1
PROMINENT_AFTER_RESPONSE_NANOS = 50_000_000  # BootUI PROMINENT_AFTER_RESPONSE_MICROS = 50_000
PROMINENT_SQL_COUNT = 3  # BootUI PROMINENT_SQL_COUNT = 3
ORIGIN_BACKGROUND_TASK = "background-task"
_ORIGIN_LABELS = {
    ORIGIN_BACKGROUND_TASK: "BackgroundTasks",
}
COLUMNS = ["Request", "Task", "What it did", "Outcome", "After the response"]
NOT_APPLICABLE = (
    "The runtime journal records none of the sql, transaction, exception, mail, ai, rest-client, "
    "and messaging sources, or their panels are disabled."
)
LIMITATIONS = [
    "Only work that carries the request's id via Python ContextVar (`BackgroundTasks`, `yield` dependency exits, "
    "and tasks or threads that inherited the request context) is seen; a worker thread or separate process started "
    "without copying context is not.",
    "Pure Python work after the response that records no SQL, transaction commit, outbound call, email, AI call, "
    "or exception is not observed.",
]
_Event = Mapping[str, object]


def not_applicable(snapshot: Snapshot) -> str | None:
    if not any(snapshot.available(source) for source in EVIDENCE_SOURCES):
        return NOT_APPLICABLE
    return ids_withheld(snapshot, "work after a response cannot be placed on a route")


def _union_nanos(spans: Sequence[tuple[int, int]]) -> int:
    union = 0
    reach = 0
    for low, high in sorted(spans):
        if high > low:
            union += max(0, high - max(low, reach))
            reach = max(reach, high)
    return union


@dataclass
class _Work:
    origin: str
    sql: int = 0
    sql_writes: int = 0
    rest: int = 0
    messages: int = 0
    mail: int = 0
    ai: int = 0
    failed: bool = False
    failure_class: str | None = None
    spans: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])

    @property
    def empty(self) -> bool:
        return not (self.sql or self.rest or self.messages or self.mail or self.ai or self.failed)

    @property
    def after_nanos(self) -> int:
        return _union_nanos(self.spans)

    @property
    def significant(self) -> bool:
        return bool(
            self.failed
            or self.sql_writes
            or self.rest
            or self.messages
            or self.mail
            or self.ai
            or self.sql >= PROMINENT_SQL_COUNT
            or self.after_nanos >= PROMINENT_AFTER_RESPONSE_NANOS
        )

    def describe(self) -> str:
        parts: list[str] = []
        if self.sql:
            parts.append(counted(self.sql, "SQL statement"))
        if self.rest:
            parts.append(counted(self.rest, "REST call"))
        if self.messages:
            parts.append(counted(self.messages, "message"))
        if self.mail:
            parts.append(counted(self.mail, "email"))
        if self.ai:
            parts.append(counted(self.ai, "AI call"))
        return ", ".join(parts) if parts else "nothing recorded"

    def outcome(self) -> str:
        if not self.failed:
            return "completed"
        return f"failed: {simple_name(self.failure_class)}" if self.failure_class else "failed"


def _event_end_ns(event: _Event) -> tuple[int, int] | None:
    """Return ``(end_ns, duration_ns)`` on the monotonic clock, else ``None``."""
    duration = monotonic_ns(event, "durationNanos") or 0
    completed = monotonic_ns(event, "completedNanos")
    if completed is not None:
        return completed, duration
    start = monotonic_ns(event, "startNanos")
    if start is not None:
        return start + duration, duration
    return None


def _collect_sql(request: Request, response_ended: int, work: _Work) -> None:
    for event in request.children.get("sql", ()):
        if event.get("provenance") != "EXECUTION":
            continue
        timing = _event_end_ns(event)
        if timing is None:
            continue
        completed, duration = timing
        if completed <= response_ended:
            continue
        work.sql += 1
        if event.get("failed") is True:
            work.failed = True
        elif isinstance((sql := event.get("sql")), str) and read_statement(sql).is_write:
            work.sql_writes += 1
        work.spans.append((max(completed - duration, response_ended), completed))


def _collect_io(request: Request, response_ended: int, work: _Work) -> None:
    counters = (("rest-client", "rest"), ("messaging", "messages"), ("mail", "mail"), ("ai", "ai"))
    for source, attr in counters:
        for event in request.children.get(source, ()):
            timing = _event_end_ns(event)
            if timing is None:
                continue
            completed, duration = timing
            if completed <= response_ended:
                continue
            setattr(work, attr, getattr(work, attr) + 1)
            if event.get("failed") is True:
                work.failed = True
            work.spans.append((max(completed - duration, response_ended), completed))


def _collect_request(request: Request, http_event: _Event) -> list[_Work] | None:
    response_ended = response_ended_at(http_event)
    if response_ended is None:
        return None
    work = _Work(ORIGIN_BACKGROUND_TASK)
    _collect_sql(request, response_ended, work)
    _collect_io(request, response_ended, work)
    return [] if work.empty else [work]


def _summary_parts(works: Sequence[_Work]) -> list[str]:
    total_sql = sum(w.sql for w in works)
    total_rest = sum(w.rest for w in works)
    total_messages = sum(w.messages for w in works)
    total_mail = sum(w.mail for w in works)
    total_ai = sum(w.ai for w in works)
    total_after = sum(w.after_nanos for w in works)
    parts: list[str] = []
    if total_sql:
        parts.append(counted(total_sql, "SQL statement"))
    if total_rest:
        parts.append(counted(total_rest, "REST call"))
    if total_messages:
        parts.append(counted(total_messages, "message"))
    if total_mail:
        parts.append(counted(total_mail, "email"))
    if total_ai:
        parts.append(counted(total_ai, "AI call"))
    if total_after:
        parts.append(f"{millis(total_after)} ms after the response")
    return parts


def _finding(
    route: str,
    eligible: int,
    exemplars: list[str],
    entries: list[tuple[str, _Work]],
) -> Finding:
    works = [work for _, work in entries]
    failed = sum(work.failed for work in works)
    prominent = any(work.significant for work in works)
    parts = _summary_parts(works)
    detail = f" ({', '.join(parts)})" if parts else ""
    failure_note = f", and {counted(failed, 'task')} failed after the response" if failed else ""
    sentence = (
        f"`{route}` ran work after the response in `BackgroundTasks` in "
        f"{len(exemplars)} of {counted(eligible, 'request')}{detail}{failure_note}."
    )
    rows = [
        [request_id, _ORIGIN_LABELS[work.origin], work.describe(), work.outcome(), f"{millis(work.after_nanos)} ms"]
        for request_id, work in entries
    ]
    checks = [
        "If the caller relies on this work, run it before returning the response, or return 202 Accepted and "
        "expose its outcome separately.",
        "`BackgroundTasks` runs after the last body byte without retries; hand work that must not be lost to a "
        "managed queue so a failure after the response is not lost.",
    ]
    return Finding(
        key=route,
        subject=route,
        sufficient=len(exemplars) >= MIN_REQUESTS,
        sentence=sentence,
        eligible=eligible,
        affected=len(exemplars),
        what_to_check=checks,
        exemplar_request_ids=exemplars[:3],
        columns=COLUMNS,
        rows=rows,
        limitations=list(LIMITATIONS),
        unlisted=None if prominent else listing.ON_REQUEST,
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    http_by_id = {
        req_id: event
        for event in snapshot.records.get("http", ())
        if (req_id := text_or_none(event.get("requestId"))) is not None
    }
    by_route: dict[str, list[Request]] = {}
    for request in project_requests(snapshot, *EVIDENCE_SOURCES):
        by_route.setdefault(request.route, []).append(request)

    findings: list[Finding] = []
    eligible = 0
    for route, requests in by_route.items():
        route_eligible = 0
        exemplars: list[str] = []
        entries: list[tuple[str, _Work]] = []
        for request in requests:
            http_event = http_by_id.get(request.request_id)
            if http_event is None:
                continue
            found = _collect_request(request, http_event)
            if found is None:
                continue
            route_eligible += 1
            if found:
                exemplars.append(request.request_id)
                entries.extend((request.request_id, work) for work in found)
        eligible += route_eligible
        if entries:
            findings.append(_finding(route, route_eligible, exemplars, entries))
    return Evaluation(eligible, findings)
