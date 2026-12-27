"""``work-after-response``: BootUI ``E/insights/WorkAfterResponse.java`` adapted for FastAPI and Python.

Observes recorded work that ran after the last response body byte (``responseEndedAt`` on the ``http`` journal event):
FastAPI ``BackgroundTasks``, ``yield`` dependency exits (including failed commits after a 2xx response), and detached
tasks (``asyncio.create_task`` / threads) that carry the request id through Python's ``ContextVar``.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sharpit.engine.capture.journal_events import (
    AFTER_RESPONSE_ERROR,
    AFTER_RESPONSE_ERROR_ORIGIN,
    ORIGIN_BACKGROUND_TASK,
    ORIGIN_DETACHED_TASK,
    ORIGIN_YIELD_DEPENDENCY,
    call_ended_at,
    dependency_exit_at,
    monotonic_ns,
    response_ended_at,
    text_or_none,
)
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
RESPONSE_EPOCH_SLACK_MILLIS = 2  # BootUI HandoffWindow.RESPONSE_TIMESTAMP_SLACK_MICROS = 2_000
_ORIGIN_ORDER = (ORIGIN_BACKGROUND_TASK, ORIGIN_YIELD_DEPENDENCY, ORIGIN_DETACHED_TASK)
_ORIGIN_LABELS = {
    ORIGIN_BACKGROUND_TASK: "BackgroundTasks",
    ORIGIN_YIELD_DEPENDENCY: "yield dependency exit",
    ORIGIN_DETACHED_TASK: "detached task",
}
_ORIGIN_PHRASES = {
    ORIGIN_BACKGROUND_TASK: "in `BackgroundTasks`",
    ORIGIN_YIELD_DEPENDENCY: "in a `yield` dependency exit",
    ORIGIN_DETACHED_TASK: "in a detached task (`create_task`)",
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
    "Closing a session or returning a pooled connection after the response without executing SQL, committing writes, "
    "or failing is not counted as work.",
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
    committed_write: bool = False
    failed: bool = False
    failure_class: str | None = None
    spans: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])

    @property
    def empty(self) -> bool:
        return not (
            self.sql or self.rest or self.messages or self.mail or self.ai or self.committed_write or self.failed
        )

    @property
    def after_nanos(self) -> int:
        return _union_nanos(self.spans)

    @property
    def significant(self) -> bool:
        return bool(
            self.failed
            or self.committed_write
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
        if self.committed_write:
            parts.append("commit after response")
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

    def record_failure(self, failure_class: str | None) -> None:
        self.failed = True
        if failure_class and self.failure_class is None:
            self.failure_class = failure_class


@dataclass(frozen=True, slots=True)
class _Boundaries:
    response_ended: int
    dep_exit: int | None
    call_ended: int | None
    response_ended_ms: int | None
    dep_exit_ms: int | None
    call_ended_ms: int | None

    def origin_for(self, end_ns: int) -> str:
        if self.call_ended is not None and end_ns > self.call_ended:
            return ORIGIN_DETACHED_TASK
        if self.dep_exit is not None and end_ns >= self.dep_exit:
            return ORIGIN_YIELD_DEPENDENCY
        return ORIGIN_BACKGROUND_TASK

    def origin_for_epoch_ms(self, epoch_ms: int) -> str:
        if self.call_ended_ms is not None and epoch_ms > self.call_ended_ms + RESPONSE_EPOCH_SLACK_MILLIS:
            return ORIGIN_DETACHED_TASK
        if self.dep_exit_ms is not None and epoch_ms >= self.dep_exit_ms:
            return ORIGIN_YIELD_DEPENDENCY
        return ORIGIN_BACKGROUND_TASK


def _boundaries(request: Request, http_event: _Event) -> _Boundaries | None:
    response_ended = response_ended_at(http_event)
    if response_ended is None:
        return None
    dep_exit = dependency_exit_at(http_event)
    call_ended = call_ended_at(http_event)
    if request.started_at is not None and request.start_nanos is not None:
        base_ms, base_ns = request.started_at, request.start_nanos
        response_ended_ms: int | None = base_ms + (response_ended - base_ns) // 1_000_000
        dep_exit_ms: int | None = None if dep_exit is None else base_ms + (dep_exit - base_ns) // 1_000_000
        call_ended_ms: int | None = None if call_ended is None else base_ms + (call_ended - base_ns) // 1_000_000
    else:
        response_ended_ms = dep_exit_ms = call_ended_ms = None
    return _Boundaries(response_ended, dep_exit, call_ended, response_ended_ms, dep_exit_ms, call_ended_ms)


def _bucket(by_origin: dict[str, _Work], origin: str) -> _Work:
    work = by_origin.get(origin)
    if work is None:
        work = by_origin[origin] = _Work(origin)
    return work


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


def _collect_sql(
    request: Request, bounds: _Boundaries, by_origin: dict[str, _Work]
) -> tuple[list[int], list[int], int]:
    """Record after-response SQL; return sorted write ends, after-response failure ends, and unplaced count."""
    write_ends: list[int] = []
    failed_after_ends: list[int] = []
    unplaced = 0
    for event in request.children.get("sql", ()):
        if event.get("provenance") != "EXECUTION":
            continue
        timing = _event_end_ns(event)
        if timing is None:
            unplaced += 1
            continue
        completed, duration = timing
        is_write = isinstance((sql := event.get("sql")), str) and read_statement(sql).is_write
        if is_write:
            write_ends.append(completed)
        if completed <= bounds.response_ended:
            continue
        work = _bucket(by_origin, bounds.origin_for(completed))
        work.sql += 1
        if event.get("failed") is True:
            failed_after_ends.append(completed)
            work.record_failure(None)
        elif is_write:
            work.sql_writes += 1
        work.spans.append((max(completed - duration, bounds.response_ended), completed))
    write_ends.sort()
    failed_after_ends.sort()
    return write_ends, failed_after_ends, unplaced


def _has_in_window(timestamps: Sequence[int], start_ns: int, end_ns: int) -> bool:
    idx = bisect.bisect_left(timestamps, start_ns)
    return idx < len(timestamps) and timestamps[idx] <= end_ns


def _is_after_response_tx_failure(
    rolled_back: bool, start_ns: int, end_ns: int, response_ended: int, failed_after_ends: Sequence[int]
) -> bool:
    """A rollback on session close carries any pre-response statement error; only failures after the response count."""
    return not rolled_back or start_ns > response_ended or _has_in_window(failed_after_ends, start_ns, end_ns)


def _collect_transactions(
    request: Request,
    bounds: _Boundaries,
    write_ends: Sequence[int],
    failed_after_ends: Sequence[int],
    by_origin: dict[str, _Work],
) -> int:
    unplaced = 0
    for event in request.children.get("transaction", ()):
        if event.get("begun", True) is not True or event.get("savepoint") is True:
            continue
        start_ns = monotonic_ns(event, "startNanos")
        duration = monotonic_ns(event, "durationNanos")
        if start_ns is None or duration is None:
            unplaced += 1
            continue
        end_ns = start_ns + duration
        if end_ns <= bounds.response_ended:
            continue
        failure = text_or_none(event.get("failureClass"))
        rolled_back = event.get("rolledBack") is True
        if failure is not None:
            if _is_after_response_tx_failure(rolled_back, start_ns, end_ns, bounds.response_ended, failed_after_ends):
                work = _bucket(by_origin, bounds.origin_for(end_ns))
                work.record_failure(failure)
                work.spans.append((max(start_ns, bounds.response_ended), end_ns))
        elif (
            not rolled_back
            and event.get("boundaryKnown", True) is True
            and _has_in_window(write_ends, start_ns, end_ns)
        ):
            work = _bucket(by_origin, bounds.origin_for(end_ns))
            work.committed_write = True
            phase_start = (
                bounds.dep_exit if work.origin == ORIGIN_YIELD_DEPENDENCY and bounds.dep_exit else bounds.response_ended
            )
            work.spans.append((max(start_ns, phase_start), end_ns))
    return unplaced


def _collect_io(request: Request, bounds: _Boundaries, by_origin: dict[str, _Work]) -> int:
    counters = (("rest-client", "rest"), ("messaging", "messages"), ("mail", "mail"), ("ai", "ai"))
    unplaced = 0
    for source, attr in counters:
        for event in request.children.get(source, ()):
            timing = _event_end_ns(event)
            if timing is None:
                unplaced += 1
                continue
            completed, duration = timing
            if completed <= bounds.response_ended:
                continue
            work = _bucket(by_origin, bounds.origin_for(completed))
            setattr(work, attr, getattr(work, attr) + 1)
            if event.get("failed") is True:
                work.record_failure(None)
            work.spans.append((max(completed - duration, bounds.response_ended), completed))
    return unplaced


def _collect_exceptions(request: Request, bounds: _Boundaries, by_origin: dict[str, _Work]) -> int:
    unplaced = 0
    for event in request.children.get("exception", ()):
        if event.get("logged") is not True:
            continue
        epoch_ms = monotonic_ns(event, "epochMillis")
        if epoch_ms is None or bounds.response_ended_ms is None:
            unplaced += 1
            continue
        if epoch_ms <= bounds.response_ended_ms + RESPONSE_EPOCH_SLACK_MILLIS:
            continue
        work = _bucket(by_origin, bounds.origin_for_epoch_ms(epoch_ms))
        work.record_failure(text_or_none(event.get("exceptionClass")))
    return unplaced


def _collect_after_error(http_event: _Event, bounds: _Boundaries, by_origin: dict[str, _Work]) -> None:
    error_class = text_or_none(http_event.get(AFTER_RESPONSE_ERROR))
    if error_class is None:
        return
    origin = text_or_none(http_event.get(AFTER_RESPONSE_ERROR_ORIGIN))
    if origin not in _ORIGIN_LABELS:
        origin = ORIGIN_BACKGROUND_TASK
    work = _bucket(by_origin, origin)
    work.record_failure(error_class)
    if bounds.call_ended is not None and not work.spans:
        phase_start = (
            bounds.dep_exit
            if origin == ORIGIN_YIELD_DEPENDENCY and bounds.dep_exit is not None
            else bounds.response_ended
        )
        if bounds.call_ended > phase_start:
            work.spans.append((phase_start, bounds.call_ended))


def _collect_request(request: Request, http_event: _Event) -> tuple[list[_Work], int] | None:
    bounds = _boundaries(request, http_event)
    if bounds is None:
        return None
    by_origin: dict[str, _Work] = {}
    write_ends, failed_after_ends, unplaced = _collect_sql(request, bounds, by_origin)
    unplaced += _collect_transactions(request, bounds, write_ends, failed_after_ends, by_origin)
    unplaced += _collect_io(request, bounds, by_origin)
    unplaced += _collect_exceptions(request, bounds, by_origin)
    _collect_after_error(http_event, bounds, by_origin)
    return [by_origin[o] for o in _ORIGIN_ORDER if o in by_origin and not by_origin[o].empty], unplaced


def _is_relevant_work_event(source: str, event: _Event) -> bool:
    if source == "sql":
        return event.get("provenance") == "EXECUTION"
    if source == "transaction":
        return event.get("begun", True) is True and event.get("savepoint") is not True
    if source == "exception":
        return event.get("logged") is True
    return True


def _count_unmatched(snapshot: Snapshot) -> int:
    index = snapshot.request_index
    unmatched = 0
    for source in EVIDENCE_SOURCES:
        if not snapshot.available(source):
            continue
        for event in snapshot.records.get(source, ()):
            if (
                text_or_none(event.get("requestId")) is not None
                and _is_relevant_work_event(source, event)
                and index.owner(event) is None
                and not index.left_out_event(event)
            ):
                unmatched += 1
    return unmatched


def _uncounted_reason(unmatched: int, unplaced: int) -> str | None:
    parts: list[str] = []
    if unmatched:
        pronoun = "it" if unmatched == 1 else "they"
        parts.append(
            f"{counted(unmatched, 'recorded event')} carrying a request id could not be matched to a retained HTTP "
            f"request, so whether {pronoun} ran after a response is not known."
        )
    if unplaced:
        pronoun = "it" if unplaced == 1 else "they"
        parts.append(
            f"{counted(unplaced, 'recorded event')} lacked a monotonic timestamp, so whether {pronoun} ran after the "
            "response is not known."
        )
    return " ".join(parts) or None


def _join_phrases(phrases: Sequence[str]) -> str:
    if len(phrases) == 1:
        return phrases[0]
    if len(phrases) == 2:
        return f"{phrases[0]} and {phrases[1]}"
    return f"{', '.join(phrases[:-1])}, and {phrases[-1]}"


def _summary_parts(works: Sequence[_Work]) -> list[str]:
    totals = (
        (sum(w.sql for w in works), "SQL statement"),
        (sum(w.rest for w in works), "REST call"),
        (sum(w.messages for w in works), "message"),
        (sum(w.mail for w in works), "email"),
        (sum(w.ai for w in works), "AI call"),
    )
    parts = [counted(total, noun) for total, noun in totals if total]
    total_after = sum(w.after_nanos for w in works)
    if total_after:
        parts.append(f"{millis(total_after)} ms after the response")
    return parts


def _failure_clause(entries: Sequence[tuple[Request, _Work]]) -> str:
    yield_2xx = [
        (req, work)
        for req, work in entries
        if work.origin == ORIGIN_YIELD_DEPENDENCY and work.failed and req.status is not None and 200 <= req.status < 300
    ]
    if yield_2xx:
        statuses = list(dict.fromkeys(req.status for req, _ in yield_2xx if req.status is not None))
        status_text = str(statuses[0]) if len(statuses) == 1 else "2xx"
        classes = list(dict.fromkeys(simple_name(w.failure_class) for _, w in yield_2xx if w.failure_class))
        cls_note = f" ({', '.join(classes[:3])})" if classes else ""
        return (
            f", and {counted(len(yield_2xx), 'yield dependency exit')} failed after a {status_text} response"
            f"{cls_note} (the client received {status_text} while the commit or teardown failed)"
        )
    failed = [work for _, work in entries if work.failed]
    if not failed:
        return ""
    classes = list(dict.fromkeys(simple_name(w.failure_class) for w in failed if w.failure_class))
    cls_note = f" ({', '.join(classes[:3])})" if classes else ""
    return f", and {counted(len(failed), 'task')} failed after the response{cls_note}"


def _checks_for(origins: Sequence[str]) -> list[str]:
    checks: list[str] = []
    if ORIGIN_YIELD_DEPENDENCY in origins:
        checks.append(
            "Move `commit()` and database writes out of `yield` dependency teardown into the endpoint, or use "
            '`Depends(..., scope="function")` (FastAPI 0.121+) so teardown runs before the response is sent.'
        )
    if ORIGIN_DETACHED_TASK in origins:
        checks.append(
            "Await tasks started with `asyncio.create_task` before returning if the caller relies on their result, "
            "or return 202 Accepted and hand work that must not be lost to a managed queue (an unawaited task's "
            "exception is lost to the caller)."
        )
    if ORIGIN_BACKGROUND_TASK in origins or not checks:
        checks.append(
            "If the caller relies on this work, run it before returning the response, or return 202 Accepted and "
            "expose its outcome separately."
        )
        checks.append(
            "`BackgroundTasks` runs after the last body byte without retries; hand work that must not be lost to a "
            "managed queue so a failure after the response is not lost."
        )
    return checks


def _finding(
    route: str,
    eligible: int,
    exemplars: list[str],
    entries: list[tuple[Request, _Work]],
) -> Finding:
    works = [work for _, work in entries]
    origins = [o for o in _ORIGIN_ORDER if any(w.origin == o for w in works)]
    prominent = any(work.significant for work in works)
    parts = _summary_parts(works)
    detail = f" ({', '.join(parts)})" if parts else ""
    where = _join_phrases([_ORIGIN_PHRASES[o] for o in origins])
    sentence = (
        f"`{route}` ran work after the response {where} in "
        f"{len(exemplars)} of {counted(eligible, 'request')}{detail}{_failure_clause(entries)}."
    )
    rows = [
        [
            req.request_id,
            _ORIGIN_LABELS[work.origin],
            work.describe(),
            work.outcome(),
            f"{millis(work.after_nanos)} ms" if work.spans else "unknown",
        ]
        for req, work in entries
    ]
    return Finding(
        key=route,
        subject=route,
        sufficient=len(exemplars) >= MIN_REQUESTS,
        sentence=sentence,
        eligible=eligible,
        affected=len(exemplars),
        what_to_check=_checks_for(origins),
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
    unplaced = 0
    for route, requests in by_route.items():
        route_eligible = 0
        exemplars: list[str] = []
        entries: list[tuple[Request, _Work]] = []
        for request in requests:
            http_event = http_by_id.get(request.request_id)
            if http_event is None:
                continue
            collected = _collect_request(request, http_event)
            if collected is None:
                continue
            found, req_unplaced = collected
            route_eligible += 1
            unplaced += req_unplaced
            if found:
                exemplars.append(request.request_id)
                entries.extend((request, work) for work in found)
        eligible += route_eligible
        if entries:
            findings.append(_finding(route, route_eligible, exemplars, entries))
    unmatched = _count_unmatched(snapshot)
    return Evaluation(eligible, findings, uncounted=_uncounted_reason(unmatched, unplaced))
