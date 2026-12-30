"""Requests projected from the journal's ``http`` records, with the events of other sources joined to them.

The http record shape is the W5a http producer's (``exchanges.http_event``):
``requestId`` (str), ``traceId`` (str, lower-case 32 hex as ``capture/exchanges.trace_id`` writes it), ``method`` (str),
``route`` (the label, ``"GET /api/x"``), ``status`` (int), ``durationNanos`` (int),
``epochMillis`` (epoch ms, BootUI's name; ``startedAt`` is a fallback), ``startNanos`` (BootUI's
``timing.startNanos``, flat: ``perf_counter_ns``, the clock of the sql event's ``completedNanos``).
Only ``requestId`` is required; a missing field reads as ``None``.

An event that carries a ``requestId`` joins that request or nothing (BootUI ``InsightsSnapshot.java:205-209``); an event
without one joins the request its ``traceId`` names. Without the http source there are no requests and nothing joins:
the caller says so rather than guess a route. The projection and each source's join are built once per snapshot
(``Snapshot.request_index``), however many kinds read them.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.collectors.insights.snapshot import LOSS_HORIZON_SLACK_MILLIS, Snapshot
from sharpit.engine.collectors.insights.text import counted


@dataclass(frozen=True)
class Request:
    request_id: str
    route: str
    trace_id: str | None
    method: str | None = None
    status: int | None = None
    duration_nanos: int | None = None
    started_at: int | None = None
    start_nanos: int | None = None
    thread: str | None = None
    children_sampled: bool = True  # False: its routine work was left out, so what it lacks is not known
    children: dict[str, list[dict[str, object]]] = field(default_factory=dict[str, list[dict[str, object]]])


def _with_children(request: Request, children: dict[str, list[dict[str, object]]]) -> Request:
    """``replace(request, children=children)`` without its look at each field: every kind copies all requests here."""
    values: dict[str, Any] = dict(vars(request))
    values["children"] = children
    return Request(**values)


class RequestIndex:
    """The retained http requests and the join of an event to one of them."""

    def __init__(self, records: tuple[dict[str, object], ...], loss_horizon: int | None = None) -> None:
        # a record without a request id (withheld by the exposure, or never written) is no request: never ``str(None)``
        projected = tuple(
            Request(
                request_id, str(r.get("route") or ""), text_or_none(r.get("traceId")), text_or_none(r.get("method")),
                count(r.get("status")), count(r.get("durationNanos")),
                count(r.get("epochMillis", r.get("startedAt"))), count(r.get("startNanos")),
                text_or_none(r.get("thread")), children_sampled=r.get("childrenSampled") is not False,
            )
            for r in records
            if (request_id := text_or_none(r.get("requestId")))
        )  # fmt: skip
        # ``RuntimeInsightsService.visibleEntries``: a request that started at or before the journal's loss horizon may
        # have lost events of its own, so judging it would read a missing statement as one that never happened.
        self.all_requests = tuple(r for r in projected if not before_loss(r, loss_horizon))
        # BootUI ``InsightsSnapshot.requests``: those whose work was recorded, for the observations that read it
        self.requests = tuple(r for r in self.all_requests if r.children_sampled)
        self.left_out = len(projected) - len(self.all_requests)
        self._by_id = {r.request_id: r for r in self.all_requests}
        self._left_out_ids = frozenset(r.request_id for r in projected if r.request_id not in self._by_id)
        self._joined: dict[str, dict[str, list[dict[str, object]]]] = {}
        self._projected: dict[tuple[bool, tuple[str, ...]], tuple[Request, ...]] = {}
        self._by_route: dict[str, list[Request]] | None = None
        self._by_trace: dict[str, Request] = {}
        for request in projected:  # a trace's owner is found among ALL requests, as BootUI's ``AiCallOwners`` does
            if request.trace_id:
                self._by_trace.setdefault(request.trace_id, request)

    def owner(self, event: dict[str, object]) -> Request | None:
        """The judged request an event belongs to. A left-out request's evidence joins none (``visibleEntries``)."""
        request_id = text_or_none(event.get("requestId"))
        if request_id:
            return self._by_id.get(request_id)
        owner = self._by_trace.get(text_or_none(event.get("traceId")) or "")
        return owner if owner is not None and owner.request_id in self._by_id else None

    def left_out_event(self, event: dict[str, object]) -> bool:
        """Whether the event is a left-out request's own or a trace-only event of it: BootUI ``visibleEntries`` drops
        it, so the coverage and the window do not count it."""
        if request_id := text_or_none(event.get("requestId")):
            return request_id in self._left_out_ids
        owner = self._by_trace.get(text_or_none(event.get("traceId")) or "")
        return owner is not None and owner.request_id in self._left_out_ids

    def by_route(self) -> dict[str, list[Request]]:
        """``requests`` by route, in journal order, grouped once."""
        if self._by_route is None:
            self._by_route = {}
            for request in self.requests:
                self._by_route.setdefault(request.route, []).append(request)
        return self._by_route

    def join(self, source: str, events: tuple[dict[str, object], ...]) -> dict[str, list[dict[str, object]]]:
        """``source``'s events by owning request id, computed once."""
        if (joined := self._joined.get(source)) is None:
            joined = self._joined[source] = {}
            for event in events:
                if (owner := self.owner(event)) is not None:
                    joined.setdefault(owner.request_id, []).append(event)
        return joined

    def project(self, snapshot: Snapshot, sources: tuple[str, ...], failures: bool = False) -> tuple[Request, ...]:
        if (projected := self._projected.get((failures, sources))) is None:
            joins = {s: self.join(s, _source_events(snapshot, s)) for s in sources}
            projected = self._projected[failures, sources] = tuple(
                _with_children(r, {s: joins[s].get(r.request_id, []) for s in sources})
                for r in (self.all_requests if failures else self.requests)
            )
        return projected


def _tx_key(event: dict[str, object]) -> tuple[str, str, int, bool, bool] | None:
    """Identity of one transaction across ``open_transactions`` and the retained ``transaction`` records."""
    start = count(event.get("startNanos"))
    if start is None or start < 0:
        return None
    if (request_id := text_or_none(event.get("requestId"))) is not None:
        owner_kind, owner_id = "r", request_id
    elif (trace_id := text_or_none(event.get("traceId"))) is not None:
        owner_kind, owner_id = "t", trace_id
    else:
        return None
    return (owner_kind, owner_id, start, event.get("savepoint") is True, event.get("nested") is True)


def unrecorded_open_transactions(
    records: tuple[dict[str, object], ...], open_transactions: tuple[dict[str, object], ...]
) -> tuple[dict[str, object], ...]:
    """Open transaction stubs not already represented among the retained ``transaction`` events."""
    if not open_transactions:
        return ()
    seen = {key for event in records if (key := _tx_key(event)) is not None}
    kept: list[dict[str, object]] = []
    for event in open_transactions:
        key = _tx_key(event)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        kept.append(event)
    return tuple(kept)


def _source_events(snapshot: Snapshot, source: str) -> tuple[dict[str, object], ...]:
    records = snapshot.records.get(source, ())
    if source == "transaction" and snapshot.available("transaction") and snapshot.open_transactions:
        return records + unrecorded_open_transactions(records, snapshot.open_transactions)
    return records


def before_loss(request: Request, loss_horizon: int | None) -> bool:
    """``beforeLoss``: it started at or before the horizon plus the slack; a request with no start time cannot be
    placed, so it is left out whenever anything was lost (fail closed)."""
    if loss_horizon is None:
        return False
    return request.started_at is None or request.started_at <= loss_horizon + LOSS_HORIZON_SLACK_MILLIS


def project_requests(snapshot: Snapshot, *sources: str) -> tuple[Request, ...]:
    """The retained http requests, each with its children from ``sources`` (recorded ones only), in journal order: those
    whose work was recorded. Shared per snapshot: read, never mutate."""
    return snapshot.request_index.project(snapshot, sources)


def requests_by_route(snapshot: Snapshot) -> dict[str, list[Request]]:
    """The requests of ``project_requests`` by route, without children: ``events_by_request`` has those, so a kind that
    reads few sources copies no request."""
    return snapshot.request_index.by_route()


def events_by_request(snapshot: Snapshot, source: str) -> dict[str, list[dict[str, object]]]:
    """``source``'s events by request id. Shared per snapshot: read, never mutate."""
    return snapshot.request_index.join(source, _source_events(snapshot, source))


def route_total(snapshot: Snapshot, route: str, kept: Sequence[Request]) -> int | None:
    """How many requests of ``route`` ended in the window, of which those ``kept`` have an event: ``None`` when sampling
    left requests out and the totals per route do not cover the window. They start at the last clear, so nothing may
    have been lost since, and no kept request may have begun before."""
    if not snapshot.unsampled:
        return len(kept)
    totals = snapshot.route_totals
    if totals is None or totals.overflow or snapshot.dropped("http"):
        return None
    since = totals.since or 0
    if (snapshot.loss_horizon or 0) > since:
        return None
    if any((request.started_at or 0) <= since for request in kept):
        return None
    total = sum(row.requests for row in totals.routes if row.route == route)
    return total if total >= len(kept) else None


def among(affected: int, kept: int, total: int | None, noun: str) -> str:
    """``affected`` of the requests of a route. The evidence of a request that was not kept has no request, so with some
    left out the number is a lower bound."""
    if total is None:
        return f"at least {counted(affected, noun)} (request sampling left others out, so their total is not known)"
    return f"{'at least ' if total > kept else ''}{affected} of {counted(total, noun)}"


def project_failures(snapshot: Snapshot, *sources: str) -> tuple[Request, ...]:
    """``project_requests`` with the requests that sampling left out and that were kept (BootUI
    ``byRouteIncludingTailRescued``): only for an observation of failures, which are recorded for every request."""
    return snapshot.request_index.project(snapshot, sources, failures=True)


def text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def most_at_once(spans: Iterable[tuple[int, int]]) -> int:
    """The most spans open at once; at equal instants a release comes before a checkout (``maxHeldTogether``)."""
    open_now = most = 0
    for _, step in sorted(edge for start, end in spans for edge in ((start, 1), (end, -1))):
        open_now += step
        most = max(most, open_now)
    return most


def ids_withheld(snapshot: Snapshot, consequence: str) -> str | None:
    """Why a kind cannot work: http events were recorded but none kept its request id (the exposure withheld them),
    so ``consequence`` (what the kind cannot do). That is not "no eligible work"; the kind says so. A request left out
    before a loss kept its id, so it is not this: ``Snapshot.ids_withheld`` is the one gate every kind reads."""
    if not snapshot.ids_withheld:
        return None
    return f"Request ids are withheld at METADATA_ONLY exposure, so {consequence} (SHARPIT_EXPOSE_VALUES)."
