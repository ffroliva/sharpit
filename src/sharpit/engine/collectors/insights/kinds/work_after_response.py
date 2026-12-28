"""``work-after-response``: BootUI ``E/insights/WorkAfterResponse.java`` adapted for FastAPI and Python.

BootUI reads the handoffs its agent propagates through executors. sharpit has no such event: it places the recorded
work of a request against three marks of its ``http`` event, all on the ``perf_counter_ns`` clock: the last response
body byte, the start of the ``yield`` dependency exits, and the end of the ASGI call.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from sharpit.engine.capture import outbound
from sharpit.engine.capture.journal_events import (
    AFTER_RESPONSE_ERROR,
    AFTER_RESPONSE_ERROR_ORIGIN,
    CALL_ENDED_AT,
    DEPENDENCY_EXIT_AT,
    ORIGIN_BACKGROUND_TASK,
    ORIGIN_DETACHED_TASK,
    ORIGIN_YIELD_DEPENDENCY,
    RESPONSE_ENDED_AT,
)
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import (
    Request,
    among,
    count,
    ids_withheld,
    project_failures,
    route_total,
    text_or_none,
)
from sharpit.engine.collectors.insights.route_phases import union_nanos
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement
from sharpit.engine.collectors.insights.text import counted, millis, simple_name
from sharpit.engine.collectors.insights.transaction_windows import Window

KIND = "work-after-response"
TITLE = "Work after the response"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"http"})
SQL, COMMIT = "SQL statement", "commit"
NOUNS = {"sql": SQL, "rest-client": "REST call", "messaging": "message", "mail": "email", "ai": "AI call"}
# messages have no producer yet: the check says that their evidence is not counted
EVIDENCE_SOURCES = ("sql", "transaction", "exception", "mail", "ai", "rest-client", "messaging")
OPTIONAL_READS: frozenset[str] = frozenset(EVIDENCE_SOURCES)
IMPLEMENTED = True

MIN_REQUESTS = 1
PROMINENT_AFTER_RESPONSE_NANOS = 50_000_000
PROMINENT_SQL_COUNT = 3
MAX_HANDOFF_NANOS = 5 * 60 * 1_000_000_000  # HandoffWindow.DEFAULT_MAX_HANDOFF
EPOCH_SLACK_NANOS = 2_000_000  # HandoffWindow.RESPONSE_TIMESTAMP_SLACK_MICROS: only an exception has no monotonic time

# origin -> (its cell, its phrase in the sentence), in the order they run
ORIGINS = {
    ORIGIN_BACKGROUND_TASK: ("BackgroundTasks or middleware", "in `BackgroundTasks` or middleware"),
    ORIGIN_YIELD_DEPENDENCY: ("yield dependency exit", "in a `yield` dependency exit"),
    ORIGIN_DETACHED_TASK: ("detached task", "in a task or thread it started (`create_task`)"),
}
COLUMNS = ["Request", "Task", "What it did", "Outcome", "After the response"]
NOT_APPLICABLE = (
    f"The runtime journal records none of the {', '.join(EVIDENCE_SOURCES[:-1])}, and {EVIDENCE_SOURCES[-1]} sources, "
    "or their panels are disabled."
)
CHECKS = [
    "If the caller relies on this work, finish it before answering, or answer 202 Accepted and report its outcome "
    "another way.",
    "If it may run later, hand it to a queue that retries, so a failure after the response is not lost.",
]
YIELD_CHECK = (
    "Commit in the endpoint instead of in the exit of a `yield` dependency, or declare the dependency with "
    '`Depends(..., scope="function")` (FastAPI 0.121 and later), whose exit runs before the response is sent.'
)
LIMITATIONS = [
    "Only recorded SQL, commits, emails, AI and outbound HTTP calls and exceptions that carry the request's id are "
    "seen: not a message to a broker or plain Python work, nor a thread or process started without the request's "
    "context.",
    outbound.LIMITATION,
    "A commit is recorded before the database answers it, so the outcome of a commit is not known unless its error "
    "left the request. An email is recorded before it is sent, or held by the development trap.",
    "A write outside a recorded transaction (autocommit mode) counts as a write of a transaction that was open then.",
    "Where work ran is judged by when it ended: middleware work in the exit phase, or a started task that ends before "
    "the request's call does, is named after that phase.",
    "A worker that a request starts and that then serves others counts as that request's work for up to 5 minutes.",
]
# what is not judged: each completes "1 recorded event ..."
UNMATCHED = "of a request that is still running, was left out by sampling or is no longer retained"
UNPLACED = "that has not ended or has no monotonic time"
LATE = "that started more than 5 minutes after the request ended"
ANSWERED = "of an exception logged after a 5xx response, which may be the one it answered"
SHARED = "that committed while another transaction was open at the same write"
_Event = dict[str, object]


def not_applicable(snapshot: Snapshot) -> str | None:
    if not any(snapshot.available(source) for source in EVIDENCE_SOURCES):
        return NOT_APPLICABLE
    return ids_withheld(snapshot, "work after a response cannot be placed on a route")


def _work_events(source: str, events: Iterable[_Event]) -> Iterator[_Event]:
    """Those that can be work: executed statements, transactions that began, exceptions that were logged."""
    for event in events:
        if source == "sql":
            wanted = event.get("provenance") == "EXECUTION"
        elif source == "transaction":
            wanted = event.get("begun", True) is True and event.get("savepoint") is not True
        else:
            wanted = source != "exception" or event.get("logged") is True
        if wanted:
            yield event


@dataclass
class _Work:
    """What one origin of one request did after its response."""

    origin: str
    did: Counter[str] = field(default_factory=Counter[str])
    wrote: bool = False
    failed: str | None = None  # the exception that ended the work, or that its commit raised
    left_exit: bool = False  # ``failed`` was raised by the exit of a ``yield`` dependency
    errors: list[str] = field(default_factory=list[str])  # recorded ones: the work may have handled them
    spans: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])

    @property
    def significant(self) -> bool:
        return bool(
            self.failed
            or self.errors
            or self.wrote
            or self.did.keys() - {SQL}
            or self.did[SQL] >= PROMINENT_SQL_COUNT
            or union_nanos(self.spans) >= PROMINENT_AFTER_RESPONSE_NANOS
        )

    @property
    def outcome(self) -> str:
        if self.failed:
            return f"failed: {self.failed}"
        if self.errors:
            return f"recorded an error: {self.errors[-1]}"
        return "unknown" if self.did[COMMIT] else "no failure recorded"


def _did(works: Iterable[_Work]) -> str:
    total: Counter[str] = Counter()
    for work in works:
        total.update(work.did)
    return ", ".join(counted(n, noun) for noun, n in total.items())


@dataclass
class _Call:
    """One request's marks, and the work found after its response by origin."""

    ended: int
    exited: int | None
    returned: int
    unknown: Counter[str]
    works: dict[str, _Work] = field(default_factory=dict[str, _Work])

    def of(self, origin: str) -> _Work:
        return self.works.setdefault(origin, _Work(origin))

    def place(self, start: int, end: int) -> _Work | None:
        """The work that something recorded from ``start`` to ``end`` is part of; ``None`` when it ended before the
        response did, or began too late to be this request's (``HandoffWindow.attaches``)."""
        if end <= self.ended:
            return None
        if start > self.returned + MAX_HANDOFF_NANOS:
            self.unknown[LATE] += 1
            return None
        floor, origin = self.ended, ORIGIN_BACKGROUND_TASK
        if end > self.returned:
            origin = ORIGIN_DETACHED_TASK
        elif self.exited is not None and end >= self.exited:
            floor, origin = self.exited, ORIGIN_YIELD_DEPENDENCY
        work = self.of(origin)
        if end > max(start, floor):
            work.spans.append((max(start, floor), end))
        return work

    def io(self, source: str, events: Iterable[_Event]) -> None:
        for event in _work_events(source, events):
            end, took = count(event.get("completedNanos")), count(event.get("durationNanos")) or 0
            if end is None:
                self.unknown[UNPLACED] += 1
            elif work := self.place(end - max(0, took), end):
                work.did[NOUNS[source]] += 1
                work.wrote |= source == "sql" and _is_write(event)
                if (
                    event.get("failed") is True and source != "mail"
                ):  # an email "fails" when the development trap holds it
                    work.errors.append(f"a failed {NOUNS[source]}")

    def _transaction_windows(self, events: Iterable[_Event]) -> list[Window]:
        windows: list[Window] = []
        for event in _work_events("transaction", events):
            start, took = count(event.get("startNanos")), count(event.get("durationNanos"))
            if start is None or took is None or took < 0:
                self.unknown[UNPLACED] += 1
            else:
                windows.append(Window(event, start, start + took))
        return windows

    def _record_failed_transaction(self, window: Window, failure: str) -> None:
        # a rollback that closes an earlier transaction can carry the error of a statement before the response
        if window.rolled_back and window.start_nanos < self.ended:
            return
        if (work := self.place(window.start_nanos, window.end_nanos)) is None:
            return
        if window.rolled_back:
            work.errors.append(simple_name(failure))
        else:
            work.failed = simple_name(failure)

    def transactions(self, events: Iterable[_Event], statements: Iterable[_Event]) -> None:
        windows = self._transaction_windows(events)
        commits: list[Window] = []
        for window in windows:
            failure = text_or_none(window.event.get("failureClass"))
            if failure is None and window.end_nanos > self.ended and window.boundary_known and not window.rolled_back:
                commits.append(window)
            elif failure:
                self._record_failed_transaction(window, failure)
        if commits:
            done = (s for s in _work_events("sql", statements) if s.get("failed") is not True and _is_write(s))
            times = (count(s.get("completedNanos")) for s in done)
            self._commits(commits, windows, sorted(at for at in times if at is not None))

    def _commits(self, commits: list[Window], windows: list[Window], writes: list[int]) -> None:
        """A commit is work when its transaction was the only one open at a write; with others open at each of them,
        whose writes they were is not known. The thread says nothing: a session is used from several."""
        starts, ends = sorted(w.start_nanos for w in windows), sorted(w.end_nanos for w in windows)
        for window in commits:
            held = writes[bisect_left(writes, window.start_nanos) : bisect_right(writes, window.end_nanos)]
            if any(bisect_right(starts, at) - bisect_left(ends, at) == 1 for at in held):
                if work := self.place(window.start_nanos, window.end_nanos):
                    work.did[COMMIT] += 1
            elif held:
                self.unknown[SHARED] += 1

    def exceptions(self, request: Request, events: Iterable[_Event]) -> None:
        for event in _work_events("exception", events):
            epoch = count(event.get("epochMillis"))
            if epoch is None or request.started_at is None or request.start_nanos is None:
                self.unknown[UNPLACED] += 1
                continue
            at = request.start_nanos + (epoch - request.started_at) * 1_000_000
            if at <= self.ended + EPOCH_SLACK_NANOS:
                continue
            if (request.status or 0) >= 500:
                self.unknown[ANSWERED] += 1
                continue
            if self.returned < at <= self.returned + EPOCH_SLACK_NANOS:
                at = self.returned
            if work := self.place(at, at):
                work.errors.append(simple_name(event.get("exceptionClass")))


def _is_write(event: _Event) -> bool:
    return isinstance((sql := event.get("sql")), str) and read_statement(sql).is_write


def _after(request: Request, http: _Event, unknown: Counter[str]) -> list[_Work] | None:
    """The work after the response of ``request``; ``None`` when its response did not end."""
    ended, returned = count(http.get(RESPONSE_ENDED_AT)), count(http.get(CALL_ENDED_AT))
    if ended is None or returned is None:
        return None
    call = _Call(ended, count(http.get(DEPENDENCY_EXIT_AT)), returned, unknown)
    for source in NOUNS:
        call.io(source, request.children[source])
    call.transactions(request.children["transaction"], request.children["sql"])
    call.exceptions(request, request.children["exception"])
    if (error := text_or_none(http.get(AFTER_RESPONSE_ERROR))) is not None:
        left_exit = http.get(AFTER_RESPONSE_ERROR_ORIGIN) == ORIGIN_YIELD_DEPENDENCY
        work = call.of(ORIGIN_YIELD_DEPENDENCY if left_exit else ORIGIN_BACKGROUND_TASK)
        work.failed, work.left_exit = simple_name(error), left_exit
    # of a request that sampling left out only failures are recorded: the rest of its work is not known
    return [work for work in call.works.values() if request.children_sampled or work.failed or work.errors]


def _failures(entries: Sequence[tuple[Request, _Work]]) -> str:
    """A failure is named after a ``yield`` dependency only when its exit raised it; what else failed is not known."""
    exits: list[str] = []
    failures: list[str] = []
    errors: list[str] = []
    for request, work in entries:
        if work.failed is None:
            errors += work.errors[-1:]
        elif work.left_exit and 200 <= (request.status or 0) < 300:
            exits.append(work.failed)
        else:
            failures.append(work.failed)
    clauses = (
        (exits, "yield dependency exit", "failed after a 2xx response was sent"),
        (failures, "failure", "after the response"),
        (errors, "recorded error", "after the response"),
    )
    return "".join(
        f", and {counted(len(names), noun)} {what} ({', '.join(list(dict.fromkeys(names))[:3])})"
        for names, noun, what in clauses
        if names
    )


def _finding(route: str, entries: list[tuple[Request, _Work]], kept: int, eligible: int | None) -> Finding:
    works = [work for _, work in entries]
    affected = list(dict.fromkeys(request.request_id for request, _ in entries))
    origins = [origin for origin in ORIGINS if any(work.origin == origin for work in works)]
    nanos = sum(union_nanos(work.spans) for work in works)
    detail = ", ".join(filter(None, (_did(works), f"{millis(nanos)} ms after the response" if nanos else "")))
    return Finding(
        key=route,
        subject=route,
        sufficient=len(affected) >= MIN_REQUESTS,
        sentence=f"`{route}` ran work after the response {' and '.join(ORIGINS[o][1] for o in origins)} in "
        f"{among(len(affected), kept, eligible, 'request')}{f' ({detail})' if detail else ''}{_failures(entries)}.",
        eligible=eligible,
        affected=len(affected),
        what_to_check=[YIELD_CHECK, *CHECKS] if ORIGIN_YIELD_DEPENDENCY in origins else CHECKS,
        exemplar_request_ids=affected[:3],
        columns=COLUMNS,
        rows=[
            [
                request.request_id,
                ORIGINS[work.origin][0],
                _did([work]) or "nothing recorded",
                work.outcome,
                f"{millis(union_nanos(work.spans))} ms" if work.spans else "unknown",
            ]
            for request, work in entries
        ],
        limitations=LIMITATIONS,
        unlisted=None if any(work.significant for work in works) else listing.ON_REQUEST,
    )


def _unmatched(snapshot: Snapshot) -> int:
    index = snapshot.request_index
    judged = {request.request_id for request in index.all_requests}
    unmatched = 0
    for source in EVIDENCE_SOURCES:
        # nearly every event has its request: the cheap question first
        others = (e for e in snapshot.records.get(source, ()) if e.get("requestId") not in judged)
        unmatched += sum(
            text_or_none(event.get("requestId")) is not None and not (index.left_out and index.left_out_event(event))
            for event in _work_events(source, others)
        )
    return unmatched


def evaluate(snapshot: Snapshot) -> Evaluation:
    http_by_id = {event.get("requestId"): event for event in snapshot.records.get("http", ())}
    unknown: Counter[str] = Counter()
    judged: dict[str, list[tuple[Request, list[_Work]]]] = {}
    for request in project_failures(snapshot, *EVIDENCE_SOURCES):
        works = _after(request, http_by_id[request.request_id], unknown)
        if works is not None and (works or request.children_sampled):
            judged.setdefault(request.route, []).append((request, works))
    findings: list[Finding] = []
    for route, requests in judged.items():
        if entries := [(request, work) for request, works in requests for work in works]:
            total = route_total(snapshot, route, [request for request, _ in requests])
            findings.append(_finding(route, entries, len(requests), total))
    unknown[UNMATCHED] = _unmatched(snapshot)
    reasons = [f"{counted(n, 'recorded event')} {what}" for what, n in unknown.items() if n]
    uncounted = f"Whether it is work after a response is not known of {'; '.join(reasons)}." if reasons else None
    return Evaluation(sum(map(len, judged.values())), findings, uncounted=uncounted)
