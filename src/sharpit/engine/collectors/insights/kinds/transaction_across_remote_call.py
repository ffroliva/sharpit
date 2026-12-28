"""``transaction-across-remote-call``: BootUI ``E/insights/TransactionAcrossRemoteCall.java`` (v2.8.0).

A physical transaction still open when an outbound HTTP or AI call starts, per route and the line that opened it, with
the connection it held and, as a labelled estimate, the request rate at which this route alone would exhaust the pool.
A line is reported only once one of its calls took 20 ms or more, since the slowest call holds the connection longest;
it is insufficient below 3 transactions. A line whose calls were all faster is counted in the check's reason.

Deviations (see ``docs/reference/matrix-updates/0.13.0-transaction-across-remote-call.tsv``):
- ``sqlEffect``, judged on the statement as it was sent, says whether a transaction wrote; BootUI reads the text;
- the time that the calls of one transaction took together is their union: ``asyncio.gather`` runs them in parallel;
- the advice says when SQLAlchemy begins and ends a transaction, where BootUI names ``@Transactional``;
- a time that was not measured is unknown, not empty or zero. SQLAlchemy reports no wait for a checkout.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum
from heapq import heappop, heappush
from itertools import accumulate

from sharpit.engine.capture import outbound
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.remote_calls import Span, ai_label, completed_span, rest_label
from sharpit.engine.collectors.insights.requests import (
    Request,
    count,
    events_by_request,
    ids_withheld,
    most_at_once,
    requests_by_route,
    text_or_none,
)
from sharpit.engine.collectors.insights.route_phases import union_nanos
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, median, millis, stable_hash, unit
from sharpit.engine.collectors.insights.transaction_windows import NO_TRANSACTIONS, Window

KIND = "transaction-across-remote-call"
TITLE = "Transactions open across remote calls"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"transaction"})
OPTIONAL_READS: frozenset[str] = frozenset({"connection", outbound.SOURCE, "ai"})
IMPLEMENTED = True

MIN_TRANSACTIONS = 3
MIN_CALL_NANOS = 20_000_000
NOT_RECORDED = "Neither REST client nor AI calls are recorded and visible, so calls cannot be placed in transactions."
COLUMNS = ["Request", "Call", "Call (ms)", "Transaction open (ms)", "Connection held (ms)", "Checkout wait (ms)"]
POOL_DEMAND = (
    "Check `pool-demand` in Runtime Insights for datasource-wide occupancy, queueing waits, and acquisition timeouts."
)
COMMIT_FIRST = (
    "SQLAlchemy begins a transaction at the first statement and keeps it, with its connection, until `commit()`, "
    "`rollback()` or `close()`: a session from a dependency stays in it while the handler awaits a call. Read what the "
    "rest of the request needs, then call `session.commit()` before the remote call; with `expire_on_commit` at its "
    "default, an attribute read afterwards runs a query and so begins the next transaction."
)
WROTE_CHECKS = [
    "Make the remote call before the write transaction begins or after it commits, so no connection waits on the "
    "network.",
    COMMIT_FIRST,
    "If the external call and database write must succeed together, consider an outbox or a compensating action "
    "instead of one open transaction.",
    POOL_DEMAND,
]
READ_ONLY_CHECKS = [
    "No SQL write was recorded inside these transactions: finish the read transaction before calling out, so no "
    "connection is held during network I/O.",
    COMMIT_FIRST,
    "If an unrecorded write belongs to the unit of work, use an outbox or compensating action rather than holding a "
    "pooled connection open across the remote call.",
    POOL_DEMAND,
]
UNKNOWN_CHECKS = [
    "Make the remote call before the transaction begins or after it commits, so no connection waits on the network.",
    COMMIT_FIRST,
    "If the call belongs to the unit of work, consider an outbox or a compensating action instead.",
    POOL_DEMAND,
]
POOL_SIZE_UNKNOWN = "The pool size of the data source is unknown, so no saturation capacity is estimated."
PLACED_BY_TIME = (
    "A call is placed in a transaction by time within its request; parallel work of the same request on another "
    "thread could be placed too."
)
UNKNOWN = "unknown"

_Event = dict[str, object]
_Relation = Callable[[int, int], bool]  # of the span between two instants to others


class _Write(Enum):
    WROTE = "wrote"
    READ_ONLY = "proven read-only"
    UNKNOWN = UNKNOWN


@dataclass(frozen=True)
class _Held:
    """The connection that was out when a call started."""

    data_source: str | None
    nanos: int
    wait_nanos: int | None
    total_nanos: int  # what the request held of the data source, over all its connections
    concurrent: int


@dataclass(frozen=True)
class _Call:
    request_id: str
    label: str
    start: int
    end: int
    window: Window
    held: _Held | None
    write: _Write

    @property
    def nanos(self) -> int:
        return self.end - self.start


@dataclass
class _Method:
    """One line that opened transactions on one route."""

    calls: list[_Call] = field(default_factory=list[_Call])
    holds: list[_Held] = field(default_factory=list[_Held])  # one per request, all of the first data source seen
    requests: dict[str, None] = field(default_factory=dict[str, None])

    def add(self, call: _Call) -> None:
        self.calls.append(call)
        if call.request_id in self.requests:
            return
        self.requests[call.request_id] = None
        held = call.held
        if held is not None and (not self.holds or self.holds[0].data_source == held.data_source):
            self.holds.append(held)

    @property
    def slowest(self) -> _Call:
        return max(self.calls, key=lambda call: call.nanos)

    @property
    def mean_hold_nanos(self) -> float:
        """The connection time of a request, 0 when no connection was seen."""
        holds = [max(held.nanos, held.total_nanos) for held in self.holds]
        return sum(holds) / len(holds) if holds else 0.0

    @property
    def concurrent(self) -> int:
        return max((call.held.concurrent for call in self.calls if call.held is not None), default=1)

    def nanos_together(self) -> int | None:
        """The median time the calls of one transaction took of it, those at the same time counted once: ``None`` when
        no transaction had two."""
        spans: dict[Window, list[tuple[int, int]]] = {}
        for call in self.calls:
            opened, closed = call.window.start_nanos, call.window.end_nanos
            spans.setdefault(call.window, []).append((call.start - opened, min(call.end, closed) - opened))
        return median([union_nanos(of_one) for of_one in spans.values()]) if len(spans) < len(self.calls) else None

    def checks(self) -> list[str]:
        states = {call.write for call in self.calls}
        if _Write.WROTE in states:
            return WROTE_CHECKS
        return READ_ONLY_CHECKS if states == {_Write.READ_ONLY} else UNKNOWN_CHECKS


def not_applicable(snapshot: Snapshot) -> str | None:
    if not snapshot.available(outbound.SOURCE) and not snapshot.available("ai"):
        return NOT_RECORDED
    return ids_withheld(snapshot, "calls cannot be placed in the transactions of a request")


def _first_open(spans: Sequence[Span], instants: Iterable[int]) -> dict[int, int]:
    """The place in ``spans`` of the first one that is open at an instant, for each of ``instants`` that has one. Both
    are walked once in time order; a span that ended is dropped once it comes first."""
    ahead = sorted(range(len(spans)), key=lambda place: spans[place][0], reverse=True)
    open_now: list[int] = []
    found: dict[int, int] = {}
    for at in sorted(set(instants)):
        while ahead and spans[ahead[-1]][0] <= at:
            heappush(open_now, ahead.pop())
        while open_now and spans[open_now[0]][1] <= at:
            heappop(open_now)
        if open_now:
            found[at] = open_now[0]
    return found


def _inside_one_of(spans: Iterable[Span]) -> _Relation:
    """Whether one of ``spans`` covers all of a span."""
    ordered = sorted(spans)
    starts, reach = [start for start, _ in ordered], list(accumulate((end for _, end in ordered), max))

    def inside(start: int, end: int) -> bool:
        before = bisect_right(starts, start)
        return before > 0 and end <= reach[before - 1]

    return inside


def _around_one_of(spans: Iterable[Span]) -> _Relation:
    """Whether a span covers all of one of ``spans``."""
    ordered = sorted(spans)
    starts, first_end = [start for start, _ in ordered], list(accumulate((end for _, end in ordered[::-1]), min))[::-1]

    def around(start: int, end: int) -> bool:
        after = bisect_left(starts, start)
        return after < len(starts) and first_end[after] <= end

    return around


def _held_at(connections: list[_Event], instants: Iterable[int]) -> dict[int, _Held]:
    """The first recorded connection of one request that was out at each instant, for those that have one."""
    timed = [
        ((start, start + held), event)
        for event in connections
        if (start := count(event.get("checkoutNanos"))) is not None
        and start >= 0
        and (held := count(event.get("durationNanos"))) is not None
        and held > 0
    ]
    by_source: dict[object, list[Span]] = {}
    for span, event in timed:
        by_source.setdefault(event.get("dataSource"), []).append(span)
    use = {name: (sum(end - start for start, end in of), most_at_once(of)) for name, of in by_source.items()}

    def describe(place: int) -> _Held:
        (start, end), event = timed[place]
        name = event.get("dataSource")
        return _Held(text_or_none(name), end - start, count(event.get("waitNanos")), *use[name])

    return {at: describe(place) for at, place in _first_open([span for span, _ in timed], instants).items()}


class _Statements:
    """``writeStateInWindow`` over the statements of one request, put in order once for all its transactions."""

    def __init__(self, snapshot: Snapshot, statements: list[_Event]) -> None:
        self._complete = snapshot.available("sql") and snapshot.dropped("sql") == 0 and snapshot.sql_capture_complete
        succeeded = [event for event in statements if event.get("failed") is not True]
        self._executed = any(event.get("provenance") == "EXECUTION" for event in succeeded)
        self._unplaced: set[object] = set()  # what those did that may have run in any transaction
        placed: dict[object, list[Span]] = {}
        for event in succeeded:
            effect, span = _effect_of(event)
            if span is None:
                self._unplaced.add(effect)
            else:
                placed.setdefault(effect, []).append(span)
        self._wrote = _around_one_of(placed.pop("write", ()))
        self._unknown = _around_one_of(
            span for effect, spans in placed.items() if effect not in (None, "read") for span in spans
        )

    def write_state(self, window: Window) -> _Write:
        if window.event.get("readOnly") is True:
            return _Write.READ_ONLY
        if not self._complete:
            return _Write.UNKNOWN
        within = window.start_nanos, window.end_nanos
        if "write" in self._unplaced or self._wrote(*within):
            return _Write.WROTE
        only_read = self._executed and not self._unplaced and not self._unknown(*within)
        return _Write.READ_ONLY if only_read else _Write.UNKNOWN


def _effect_of(event: _Event) -> tuple[object, Span | None]:
    """What a statement did and when. One that has no time may be any transaction's: a write then counts as its own, and
    anything else is unknown."""
    if event.get("provenance") != "EXECUTION":
        return UNKNOWN, None
    effect, span = event.get("sqlEffect", UNKNOWN), completed_span(event)
    if span is None and effect != "write":
        return UNKNOWN, None
    return effect, span


def _timed(events: Iterable[_Event]) -> Iterator[tuple[_Event, int, int]]:
    for event in events:
        if (span := completed_span(event)) is not None:
            yield event, *span


def _calls_in_transactions(
    windows: Sequence[Window], ai: list[tuple[_Event, int, int]], rest: list[tuple[_Event, int, int]]
) -> Iterator[tuple[str, int, int, Window]]:
    """Each call that started in a transaction: its label, its span and the outermost transaction. An HTTP call inside
    an AI call that is counted is the same wait, so it is left out."""
    longest_first = sorted(windows, key=Window.span, reverse=True)
    spans = [(window.start_nanos, window.end_nanos) for window in longest_first]
    outermost = _first_open(spans, (start for _, start, _ in (*ai, *rest)))
    counted_ai = [(event, start, end) for event, start, end in ai if start in outermost]
    for event, start, end in counted_ai:
        yield ai_label(event), start, end, longest_first[outermost[start]]
    in_ai_call = _inside_one_of((start, end) for _, start, end in counted_ai)
    for event, start, end in rest:
        if start in outermost and not in_ai_call(start, end):
            yield rest_label(event), start, end, longest_first[outermost[start]]


def _hold_text(method: _Method) -> str:
    if not method.holds:
        return ""
    holds = [held.nanos for held in method.holds]
    middle, longest = median(holds), max(holds)
    text = f", and its connection was held a median {millis(middle)} ms"
    if longest > middle:
        text += f" (max {millis(longest)} ms)"
    if (wait := max((held.wait_nanos or 0 for held in method.holds), default=0)) > 0:
        text += f", waiting up to {millis(wait)} ms for a checkout"
    return text


def _call_text(method: _Method) -> str:
    middle, first, slowest = median([call.nanos for call in method.calls]), method.calls[0], method.slowest
    text = f"its calls took a median {millis(middle)} ms"
    if slowest.nanos > middle:
        text += f", the slowest {millis(slowest.nanos)} ms"
        if slowest.label != first.label:
            text += f" (`{slowest.label}`)"
    return text


def _together_text(method: _Method) -> str:
    if (together := method.nanos_together()) is None:
        return ""
    return (
        f" Together the calls of one transaction took a median {millis(together)} ms of it, with calls at the same "
        "time counted once."
    )


def _capacity(snapshot: Snapshot, method: _Method) -> tuple[str, list[str]]:
    """The capacity note, or why there is none."""
    mean = method.mean_hold_nanos
    if not mean:
        return "", []
    data_source = method.holds[0].data_source
    pool = None if data_source is None else snapshot.pool_size(data_source)
    if pool is None:
        return "", [POOL_SIZE_UNKNOWN]
    most = method.concurrent
    concurrent = f" (up to {most} concurrent checkouts per request)" if most > 1 else ""
    per_second = max(1, int(pool * 1_000_000_000 / mean + 0.5))
    return (
        f" Capacity note: at mean {millis(int(mean + 0.5))} ms connection-time per request{concurrent}, about "
        f"{per_second} requests/s on this route would saturate all {pool} connections of `{data_source}` (assuming "
        "steady arrivals and no other routes sharing the pool)."
    ), []


def _finding(snapshot: Snapshot, route: str, name: str, method: _Method, eligible: int) -> Finding:
    transactions = len(method.requests)
    sufficient = transactions >= MIN_TRANSACTIONS
    capacity, limitations = _capacity(snapshot, method) if sufficient else ("", [])
    sentence = (
        f"`{route}`: `{name}` kept its transaction open across a call to `{method.calls[0].label}` in {transactions} "
        f"of {counted(eligible, unit(route))} that both called out and opened a transaction; "
        f"{_call_text(method)}{_hold_text(method)}.{_together_text(method)}{capacity}"
    )
    return Finding(
        key=f"{route}:{stable_hash(name)}",
        subject=route,
        sufficient=sufficient,
        sentence=sentence if sufficient else f"{sentence} Reported from {MIN_TRANSACTIONS} transactions.",
        eligible=eligible,
        affected=transactions,
        what_to_check=method.checks(),
        exemplar_request_ids=list(method.requests)[:3],
        columns=COLUMNS,
        rows=[_row(call) for call in method.calls],
        limitations=[
            *limitations,
            PLACED_BY_TIME,
            *([outbound.LIMITATION] if snapshot.available(outbound.SOURCE) else []),
        ],
    )


def _row(call: _Call) -> list[str]:
    held = call.held
    wait = None if held is None else held.wait_nanos
    return [
        call.request_id,
        call.label,
        millis(call.nanos),
        millis(call.window.span()),
        UNKNOWN if held is None else millis(held.nanos),
        UNKNOWN if wait is None else millis(wait),
    ]


def _name(window: Window) -> str:
    """The line that opened the transaction, or BootUI's word when it is not known."""
    method = text_or_none(window.event.get("method"))
    return "transaction" if method in (None, UNKNOWN) else method


class _Sources:
    """The events of each source the check reads, by request id."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.ai, self.rest, self.connections, self.statements = (
            events_by_request(snapshot, source) for source in ("ai", outbound.SOURCE, "connection", "sql")
        )

    def judge(self, request: Request, methods: dict[str, _Method]) -> bool:
        """Whether ``request`` both called out and opened a transaction; its calls inside one go to ``methods``."""
        request_id = request.request_id
        found = self.snapshot.transaction_windows.get(request_id, NO_TRANSACTIONS).windows
        windows = [window for window in found if window.independent]
        ai, rest = (list(_timed(calls.get(request_id, ()))) for calls in (self.ai, self.rest))
        if not windows or not (ai or rest):
            return False
        calls = list(_calls_in_transactions(windows, ai, rest))
        held = _held_at(self.connections.get(request_id, []), (start for _, start, _, _ in calls))
        statements = _Statements(self.snapshot, self.statements.get(request_id, []))
        for label, start, end, window in calls:
            call = _Call(request_id, label, start, end, window, held.get(start), statements.write_state(window))
            methods.setdefault(_name(window), _Method()).add(call)
        return True


def evaluate(snapshot: Snapshot) -> Evaluation:
    sources = _Sources(snapshot)
    findings: list[Finding] = []
    eligible = fast = 0
    for route, requests in requests_by_route(snapshot).items():
        methods: dict[str, _Method] = {}
        in_route = sum(sources.judge(request, methods) for request in requests)
        eligible += in_route
        # calls all under the minimum are not a finding: more traffic would not make them slower
        slow = {name: method for name, method in methods.items() if method.slowest.nanos >= MIN_CALL_NANOS}
        fast += len(methods) - len(slow)
        findings += [_finding(snapshot, route, name, method, in_route) for name, method in slow.items()]
    return Evaluation(eligible, findings, _fast_transactions(fast))


def _fast_transactions(methods: int) -> str | None:
    """``JudgedWithoutFinding.fastTransactions``."""
    if not methods:
        return None
    return (
        f"{counted(methods, 'transactional method')} kept a transaction open only across calls under "
        f"{MIN_CALL_NANOS // 1_000_000} ms, so {'it is' if methods == 1 else 'they are'} not reported."
    )
