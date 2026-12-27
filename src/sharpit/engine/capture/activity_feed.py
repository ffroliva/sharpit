"""The journal-fed Live Activity feed: selection, panel gate, row ids, parents and the N+1 flag.

Port of BootUI ``JournalActivityFeed.render`` (``JournalActivityFeed.java:191-318``) and
``JournalActivityReports.report`` (``JournalActivityReports.java:90-99,141-147``) over a bounded window of the
journal (``RuntimeJournal.feed_window``). Masking first (D-shown): every decision reads the shown value; only the
selected events are masked whole. Under ``METADATA_ONLY`` the feed reads nothing (D-metadata).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, TypeGuard, cast

from sharpit.engine.capture.activity_decision import Decision, Memo, ShownValues, decide, duration_ms
from sharpit.engine.capture.activity_rows import RENDERERS, RowContext, readable, render, row_severity, row_time
from sharpit.engine.capture.activity_shape import kpis_from
from sharpit.engine.capture.journal_events import text_or_none
from sharpit.engine.capture.request_journal import AiCallOwners, has_text, panel_of
from sharpit.engine.capture.routes import route_of
from sharpit.engine.sqltext import is_select_fingerprint

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import FeedEvent, FeedWindow, RuntimeJournal
    from sharpit.engine.capture.request_sampler import RequestSampler
    from sharpit.settings import SharpitSettings

MAX_SELECTS_PER_REQUEST = 16  # JournalActivityFeed.java:83-84
MAX_SELECT_KEY_LENGTH = 512
FEED_WINDOW_EVENTS = 200  # D-window: measured on a workstation and a runner (spike 2026-12-07)
TEXT_WINDOW_EVENTS = 200  # D-q, D-window: a text query scans the newest 200 events (spike 2026-12-07)
JOURNAL_SOURCE = "Runtime journal"  # JournalActivityReports.SOURCE
WINDOW_WARNING = (
    "Searched the newest {searched} of {retained} retained entries; older ones may match too. Narrow the query, or "
    "open Live Activity."
)
LEFT_OUT_WARNING = (  # BootUI says how many it kept in Runtime Insights only
    "Adaptive sampling kept {kept} of {total} requests since the application started; of the others routine requests "
    "and their work are not listed, and the rates per minute are not known."
)

Decided = tuple["FeedEvent", Decision]


@dataclass(frozen=True, slots=True)
class FeedFilter:
    """``JournalActivityFeed.Filter`` (``JournalActivityFeed.java:1326-1358``): which rows the feed shows."""

    type: str | None = None
    severity: str | None = None
    since: int = 0
    route: str | None = None
    run: str | None = None
    request_id: str | None = None
    no_request: bool = False
    text: str | None = None  # D-q: matched on the masked rows over the text window

    @classmethod
    def of(
        cls,
        *,
        type: str | None = None,  # noqa: A002 - the query parameter's name
        severity: str | None = None,
        since: int | None = None,
        route: str | None = None,
        run: str | None = None,
        request_id: str | None = None,
        no_request: str | bool | None = None,
        text: str | None = None,
    ) -> FeedFilter:
        """The filter of a request's parameters; a blank one is absent (``BlankStrings.blankToNullTrimmed``); a
        ``no_request`` that is no boolean is unset (D-norequest)."""
        flag = bool(no_request_flag(no_request))
        return cls(
            _blank(type),
            _blank(severity),
            since or 0,
            _blank(route),
            _blank(run),
            _blank(request_id),
            flag,
            _blank(text),
        )

    @property
    def journal_only(self) -> bool:
        """``JournalActivityReports.hasJournalOnlyFilter``: a filter the buffer feed cannot honour is set."""
        return self.route is not None or self.run is not None or self.request_id is not None or self.no_request

    def accepts(
        self, row_type: str, severity: str, time: int, request: str | None, on_route: AbstractSet[str] | None
    ) -> bool:
        """``Filter.accepts``, over the decision's type, severity and time and the shown request that owns the row."""
        if time <= self.since:
            return False
        if self.type is not None and row_type != self.type.upper():
            return False
        if self.severity is not None and severity != self.severity.upper():
            return False
        if self.request_id is not None and self.request_id != request:
            return False
        if on_route is not None and request not in on_route:
            return False
        return not self.no_request or request is None

    def matches(self, row: Mapping[str, Any]) -> bool:
        """``McpAgentViews.liveActivity``'s text match (``McpAgentViews.java:237-240``) on the masked row: summary,
        detail, path or method, case-insensitive; never the correlation id (D-q)."""
        if self.text is None:
            return True
        needle = self.text.lower()
        return any(needle in str(row[key]).lower() for key in _TEXT_KEYS if row[key])


_TEXT_KEYS = ("summary", "detail", "path", "method")


_JAVA_TRIM = "".join(map(chr, range(0x21)))  # String.trim: every char <= U+0020


def _with(context: RowContext, **changes: Any) -> RowContext:
    """A copy of ``context`` with ``changes``, every other field kept; typed, so its result type is plain."""
    return cast("RowContext", replace(context, **changes))  # pyright: ignore[reportUnnecessaryCast]


def _blank(value: str | None) -> str | None:
    """``BlankStrings.blankToNullTrimmed``: ``isBlank`` (Java whitespace), then ``trim``."""
    return value.strip(_JAVA_TRIM) if value is not None and has_text(value) else None


_TRUE_VALUES = frozenset(("true", "on", "yes", "1"))  # Spring's StringToBooleanConverter
_FALSE_VALUES = frozenset(("false", "off", "no", "0"))


def no_request_flag(value: str | bool | None) -> bool | None:
    """``noRequest`` bound as Spring binds BootUI's ``boolean`` parameter (``LiveActivityController.java:609``):
    blank is the default, false; ``None`` when the value is not a boolean Spring accepts (D-norequest)."""
    if value is None or isinstance(value, bool):
        return bool(value)
    text = value.strip(_JAVA_TRIM).lower()
    if text in _TRUE_VALUES:
        return True
    return False if not text or text in _FALSE_VALUES else None


NO_FILTER = FeedFilter()


@dataclass(frozen=True, slots=True)
class Feed:
    """``JournalActivityFeed.Feed`` and the report's KPIs, sources and warnings
    (``JournalActivityReports.java:114-120``): the shown rows, the per-type counts of every row before the filters,
    the KPIs of the window and the window warning."""

    entries: list[dict[str, Any]]
    type_counts: dict[str, int]
    kpis: dict[str, Any]
    warnings: list[str]
    sources: list[str]


@dataclass(frozen=True, slots=True)
class RowDetails:
    """``JournalRowDetails`` for D-details: the masked principal of each exchange the buffer holds, by its id (the
    request id), and the exception store's group by its id; ``None`` for a buffer or store that is off."""

    exchanges: Mapping[str, Mapping[str, Any]] | None = None
    group_of: Callable[[str], Mapping[str, Any] | None] | None = None

    @classmethod
    def of(
        cls,
        exchanges: Iterable[Mapping[str, Any]] | None,
        group_of: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> RowDetails:
        """The details of one read: the exchange rows indexed once by id."""
        return cls(None if exchanges is None else {str(row["id"]): row for row in exchanges}, group_of)


NO_DETAILS = RowDetails()


def panel_gate(settings: SharpitSettings) -> Callable[[str], bool]:
    """Whether a panel is enabled; a panel id with no settings entry is disabled (fail closed)."""
    panels = settings.panels

    def enabled(panel: str) -> bool:
        entry = panels.get(panel)
        return entry is not None and entry.enabled

    return enabled


def _source_enabled(source: str, panel_enabled: Callable[[str], bool], panels: Mapping[str, object]) -> bool:
    """``JournalActivityReports.panelEnabled`` for the journal feed, fail closed: a source with no panel, a panel with
    no settings entry (whatever the predicate says), or a predicate that raises gives no rows."""
    panel = panel_of({"source": source})
    if panel is None or panel not in panels:
        return False
    try:
        return bool(panel_enabled(panel))
    except Exception:  # noqa: BLE001 - a failing panel predicate hides its rows (JournalActivityReports.java:141-147)
        return False


class _Masked:
    """The whole masked events of one read, each masked once, on the read's shared memo."""

    def __init__(self, journal: RuntimeJournal, memo: Memo) -> None:
        self._journal = journal
        self._memo = memo
        self._done: dict[int, dict[str, object]] = {}

    def read(self, source: str, events: list[dict[str, object]]) -> tuple[dict[str, object], ...]:
        """``events`` of ``source`` masked whole in one read, on the read's memo."""
        return self._journal.masked_events(source, events, self._memo)

    def seed(self, event: dict[str, object], masked: dict[str, object]) -> None:
        self._done[id(event)] = masked

    def __call__(self, source: str, event: dict[str, object]) -> dict[str, object]:
        key = id(event)
        if key not in self._done:
            self._done[key] = self._journal.masked_events(source, (event,), self._memo)[0]
        return self._done[key]


def _row_id(journal: RuntimeJournal, feed: FeedEvent, decision: Decision) -> str:
    """A REQUEST row's id is its shown request id (the exchange's id); other rows ``<runId>-<sequence>``."""
    if decision.source == "http" and decision.request_id is not None:
        return decision.request_id
    return f"{journal.run_id}-{feed.sequence}"


def _requests(decided: list[Decided]) -> dict[str | None, Decided]:
    """The shown requests of the window by shown request id, each a row the feed renders; the newest wins, as
    BootUI's map filled oldest first (``JournalActivityFeed.java:209-213``)."""
    requests: dict[str | None, Decided] = {}
    for feed, decision in decided:  # newest first
        if decision.source == "http" and decision.request_id is not None and readable(decision, feed.stamp):
            requests.setdefault(decision.request_id, (feed, decision))
    return requests


def count_select(selects: dict[str, int], key: str) -> bool:
    """``JournalActivityFeed.countSelect``: count one SELECT key of a request; False when it replaced another."""
    if len(key) > MAX_SELECT_KEY_LENGTH:
        key = hashlib.sha256(key.encode()).hexdigest()
    replaced = key not in selects and len(selects) >= MAX_SELECTS_PER_REQUEST
    if replaced:
        del selects[min(selects, key=selects.__getitem__)]  # the least frequent, the first of a tie
    selects[key] = selects.get(key, 0) + 1
    return not replaced


def _selects(decided: list[Decided], shown: ShownValues) -> dict[str, dict[str, int]]:
    """Each shown request's SELECT counts, keyed by the shown SQL, whitespace-collapsed (D-nplus1): the ``sql`` field
    masked alone through a reduced event once per distinct raw statement, on the read's memo. Only an executed
    statement of a shown request id counts (``JournalActivityFeed.java:218-223``); the key is never shown."""
    selects: dict[str, dict[str, int]] = {}
    for feed, decision in reversed(decided):  # oldest first, as BootUI counts
        if decision.source != "sql" or not decision.executed or decision.request_id is None:
            continue
        text = shown.text("sql", "sql", feed.event.get("sql"))
        key = None if text is None else " ".join(text.split())
        if key is not None and is_select_fingerprint(key):
            count_select(selects.setdefault(decision.request_id, {}), key)
    return selects


def _joined(decision: Decision, stamp: int) -> dict[str, object]:
    """What ``AiCallOwners`` reads of an event, built from its decision only: the shown ids, the row time (the ring
    stamp for an AI call without an epoch) and the duration; never a raw event."""
    return {
        "source": decision.source,
        "requestId": decision.request_id,
        "traceId": decision.trace_id,
        "executionId": decision.execution_id,
        "epochMillis": row_time(decision, stamp),
        "durationNanos": decision.duration_nanos,
    }


def _owners(journal: RuntimeJournal, requests: Mapping[str | None, Decided]) -> AiCallOwners:
    """``AiCallOwners`` over the shown requests (``JournalActivityFeed.java:208-213``)."""
    owners = AiCallOwners(journal.evicted_request_of)
    for feed, decision in requests.values():
        owners.learn(_joined(decision, feed.stamp))
    return owners


def _parent(decision: Decision, owner: str | None, requests: Mapping[str | None, Decided]) -> str | None:
    """``JournalActivityFeed.parentOf``: the request that owns the row (its shown request id, else, for an AI call,
    the request ``AiCallOwners`` attributes it to), only when the feed shows it. sharpit renders no execution rows, so
    an event of an execution has no parent."""
    return None if decision.source == "http" or owner not in requests else owner


def _label_route(shown: Mapping[str, object], templated: bool) -> str | None:
    """The route of a label: the shown template, else ``route_of`` over the shown path; withheld gives none."""
    if templated:
        template = shown.get("routeTemplate")
        return template if isinstance(template, str) and template.strip() else None
    path = shown.get("path")
    return route_of(None, path)[0] if isinstance(path, str) else None


def _route_label(event: Mapping[str, object], shown: ShownValues) -> tuple[str, str] | None:
    """``RouteLabel.of`` (``JournalActivityFeed.java:1220-1222``) from shown values only: the method, and the template
    or, for a request without one, the path masked as ``path``, in one reduced event per distinct raw pair. The stored
    ``route`` string is never read; a withheld template or path gives no label (fail closed)."""
    method, template, path = event.get("method"), event.get("routeTemplate"), event.get("path")
    values = {"method": method} if isinstance(method, str) else {}
    if isinstance(template, str) and template.strip():
        values["routeTemplate"] = template
    elif isinstance(path, str):
        values["path"] = path
    else:
        return None
    seen = shown.fields("http", values)
    route = _label_route(seen, "routeTemplate" in values)
    if route is None:
        return None
    return _verb(seen.get("method")), route


def _verb(method: object) -> str:
    """``RouteLabel.normalizeMethod`` over a shown method: blank or withheld is ``UNKNOWN``."""
    return method.strip().upper() if isinstance(method, str) and method.strip() else "UNKNOWN"


def _on_route(requests: Mapping[str | None, Decided], route: str, shown: ShownValues) -> set[str]:
    """``JournalActivityFeed.requestsOnRoute``: the shown requests whose label is ``route`` as ``METHOD /template``
    or ``/template``."""
    matching: set[str] = set()
    for request_id, (feed, _) in requests.items():
        label = _route_label(feed.event, shown)
        if request_id is not None and label is not None and route in (f"{label[0]} {label[1]}", label[1]):
            matching.add(request_id)
    return matching


def _cap(limit: int | None, settings: SharpitSettings) -> int:
    """The rows a read returns: ``activity_max_entries`` by default and at most (D-limit)."""
    maximum = settings.activity_max_entries
    return maximum if not limit or limit <= 0 else min(limit, maximum)


def _mask_window(window: FeedWindow, shown: ShownValues, masked: _Masked) -> None:
    """D-q: the text window masked whole, once per source on the read's memo; ``shown`` and ``masked`` are seeded
    from it, so deciding, the N+1 keys and rendering mask nothing more."""
    by_source: dict[str, list[dict[str, object]]] = {}
    for feed in window.events:
        by_source.setdefault(str(feed.event.get("source")), []).append(feed.event)
    for source, events in by_source.items():
        for raw, seen in zip(events, masked.read(source, events), strict=True):
            masked.seed(raw, seen)
            shown.seed(source, raw, seen)


def _decide(window: FeedWindow, shown: ShownValues) -> list[Decided]:
    return [(feed, d) for feed in window.events if (d := decide(feed.event, shown)) is not None]


def _decided(
    journal: RuntimeJournal,
    settings: SharpitSettings,
    panel_enabled: Callable[[str], bool],
    shown: ShownValues,
    masked: _Masked,
    text: bool,
) -> tuple[FeedWindow, list[Decided], list[Decided]]:
    """The rows' window and its decided events, newest first, of the sources whose panel is enabled, and the decided
    events of the default window, which the type counts and KPIs read. With a text query the rows come from the newest
    ``TEXT_WINDOW_EVENTS``, masked whole first (D-q), while the counts and KPIs stay the default read's, as BootUI
    returns the report's (``McpAgentViews.java:303-307``); the events both windows hold are decided once."""
    sources = frozenset(source for source in RENDERERS if _source_enabled(source, panel_enabled, settings.panels))
    default_window = journal.feed_window(sources, FEED_WINDOW_EVENTS)
    if not text:
        decided = _decide(default_window, shown)
        return default_window, decided, decided
    window = journal.feed_window(sources, TEXT_WINDOW_EVENTS)._replace(unbroken_from=default_window.unbroken_from)
    _mask_window(window, shown, masked)  # seeds ``shown``: the shared events decide without a reduced event
    default = _decide(default_window, shown)
    by_sequence = {feed.sequence: d for feed, d in default}
    rows = [(feed, d) for feed in window.events if (d := by_sequence.get(feed.sequence) or decide(feed.event, shown))]
    return window, rows, default


def _warnings(window: FeedWindow, window_warning: bool, sampler: RequestSampler | None) -> list[str]:
    """BootUI's sentence on a filtered agent read when the ring retains more events than the read examined
    (D-window, D-warning; ``McpAgentViews.java:283-293``), and that sampling left requests out, which BootUI's report
    does not say (``JournalActivityReports.java:114-120``)."""
    found: list[str] = []
    if _left_out(sampler):
        found.append(LEFT_OUT_WARNING.format(kept=sampler.sampled, total=sampler.sampled + sampler.unsampled))
    if window_warning and window.examined < window.retained:
        found.append(WINDOW_WARNING.format(searched=window.examined, retained=window.retained))
    return found


def _left_out(sampler: RequestSampler | None) -> TypeGuard[RequestSampler]:
    return sampler is not None and sampler.unsampled > 0


def _exchange(decision: Decision) -> dict[str, Any]:
    """What ``kpis_from`` reads of a request, from its decision; the slowest one's method, path and route are added
    from its masked event."""
    start_ns = (decision.epoch_millis or 0) * 1_000_000
    shape = dict.fromkeys(("method", "path", "route", "routeSource"))
    return {**shape, "durationMs": duration_ms(decision), "startNs": start_ns, "status": decision.status}


def _shown_route(exchange: dict[str, Any], shown: Mapping[str, object]) -> None:
    """The slowest exchange's shown method and path, and its route from ``route_of`` over the shown template and
    path (``JournalActivityFeed.java:352-372``)."""
    template, path = text_or_none(shown.get("routeTemplate")), text_or_none(shown.get("path"))
    exchange["method"], exchange["path"] = _verb(shown.get("method")), path
    if template is not None or path is not None:
        exchange["route"], exchange["routeSource"] = route_of(template, path or "")


def _kpis(
    decided: list[Decided], unbroken_from: int, masked: _Masked, health: str | None, left_out: bool
) -> dict[str, Any]:
    """``JournalActivityFeed.kpis`` (``JournalActivityFeed.java:330-426``) over the window's decisions, oldest first
    as BootUI walks its entries; only the slowest request is masked whole, for its path and route. The rates and the
    percentiles leave out the events older than the unbroken run, which the journal kept because they failed or were
    slow; the slowest request, the slowest statement and the exceptions are facts of every event. A rate whose events
    are all of that older kind is ``None``: nothing was measured. So are both rates once ``left_out``: sampling left out
    requests with their work, and the percentiles leave out those of them that were kept."""
    oldest = decided[::-1]
    requests = [(feed, _exchange(d), d.sampled) for feed, d in oldest if d.source == "http" and readable(d, feed.stamp)]
    slowest = max(requests, key=lambda item: item[1]["durationMs"], default=None)  # the first of a tie, as kpis_from
    if slowest is not None:
        _shown_route(slowest[1], masked("http", slowest[0].event))
    statements = [(feed, d) for feed, d in oldest if d.source == "sql" and d.executed]
    groups = {d.group_id for _, d in oldest if d.source == "exception" and d.group_id is not None}
    statement_durations = (duration_ms(d) for _, d in statements)
    max_sql_ms = max((ms for ms in statement_durations if ms is not None), default=None)
    stamped = [(feed, d.epoch_millis) for feed, d in statements if d.epoch_millis is not None]
    sql_stamps = [stamp for feed, stamp in stamped if feed.sequence >= unbroken_from]
    exchanges = [exchange for feed, exchange, sampled in requests if sampled and feed.sequence >= unbroken_from]
    kpis = kpis_from(
        health,
        exchanges,
        sql_stamps,
        max_sql_ms,
        len(groups),
        None if slowest is None else slowest[1],
    )
    if left_out:
        kpis["requestsPerMinute"] = None
        if not exchanges:
            kpis["errorRatePercent"] = None
    if left_out or (stamped and not sql_stamps):
        kpis["sqlPerMinute"] = None
    return kpis


def _ordered(decided: list[Decided]) -> list[Decided]:
    """The events that render, by time then sequence, newest first (``JournalActivityFeed.java:294-296``)."""
    readable_ = [(feed, d) for feed, d in decided if readable(d, feed.stamp)]
    return sorted(readable_, key=lambda item: (row_time(item[1], item[0].stamp) or 0, item[0].sequence), reverse=True)


def _type_counts(ordered: list[Decided]) -> dict[str, int]:
    """The rows per type, before the filters (``JournalActivityFeed.java:298-301``)."""
    counts: dict[str, int] = {}
    for _, decision in ordered:
        counts[decision.type] = counts.get(decision.type, 0) + 1
    return counts


def render_feed(
    journal: RuntimeJournal,
    settings: SharpitSettings,
    query: FeedFilter = NO_FILTER,
    limit: int | None = None,
    panel_enabled: Callable[[str], bool] | None = None,
    health: str | None = None,
    details: RowDetails = NO_DETAILS,
    window_warning: bool = False,
) -> Feed | None:
    """``JournalActivityFeed.render`` over the journal window: the rows ``query`` accepts, newest first, at most
    ``limit``, and the per-type counts of every row; ``None`` under ``METADATA_ONLY`` (the caller serves the buffer
    feed, D-metadata). Filters read decisions and shown labels only; only the rows returned are masked whole.
    ``window_warning`` is set by a filtered agent read, the only read that names its window (D-warning)."""
    masker = journal.masker
    if masker.mask_text("") is None:  # METADATA_ONLY withholds every text: read nothing
        return None
    memo: Memo = {}
    shown = ShownValues(journal.masked_events, memo, masker)
    masked = _Masked(journal, memo)
    enabled = panel_enabled or panel_gate(settings)
    window, decided, default = _decided(journal, settings, enabled, shown, masked, query.text is not None)
    ordered = _ordered(decided)
    report = partial(
        Feed,
        type_counts=_type_counts(ordered if default is decided else _ordered(default)),
        kpis=_kpis(default, window.unbroken_from, masked, health, _left_out(journal.sampler)),
        warnings=_warnings(window, window_warning, journal.sampler),
        sources=[JOURNAL_SOURCE],
    )
    if query.run is not None and query.run != journal.run_id:
        return report([])
    requests = _requests(decided)
    context = RowContext(
        stamp=0,
        masker=masker,
        request_slow_ms=settings.activity_request_slow_threshold_ms,
        sql_slow_ms=settings.sql_trace_slow_query_threshold_millis,
    )
    read = _Read(
        journal=journal,
        settings=settings,
        query=query,
        context=context,
        masked=masked,
        requests=requests,
        owners=_owners(journal, requests),
        selects=_selects(decided, shown),
        details=details,
        on_route=None if query.route is None else _on_route(requests, query.route, shown),
    )
    rows: list[dict[str, Any]] = []
    cap = _cap(limit, settings)
    for feed, decision in ordered:
        if len(rows) >= cap:
            break
        if (row := read.row(feed, decision)) is not None:
            rows.append(row)
    return report(rows)


@dataclass(frozen=True, slots=True)
class _Read:
    """What one read shares while it renders its rows."""

    journal: RuntimeJournal
    settings: SharpitSettings
    query: FeedFilter
    context: RowContext
    masked: _Masked
    requests: Mapping[str | None, Decided]
    owners: AiCallOwners
    selects: Mapping[str, Mapping[str, int]]
    details: RowDetails
    on_route: AbstractSet[str] | None

    def row(self, feed: FeedEvent, decision: Decision) -> dict[str, Any] | None:
        """The row of one event, completed and detailed, when the query accepts it and its text matches; the filters
        read the decision, the text match the masked row (D-q)."""
        here = _with(self.context, stamp=feed.stamp)
        owner = self.owners.owner_of(_joined(decision, feed.stamp))
        time = row_time(decision, feed.stamp) or 0
        if not self.query.accepts(decision.type, row_severity(decision, here), time, owner, self.on_route):
            return None
        row = _rendered(feed, decision, here, self.requests, self.masked)
        if row is None:
            return None
        row = _completed(row, self.journal, feed, decision, owner, self.requests, self.selects, self.settings)
        row = _detailed(row, decision, self.details)
        return row if self.query.matches(row) else None


def _detailed(row: dict[str, Any], decision: Decision, details: RowDetails) -> dict[str, Any]:
    """``JournalRowDetails.apply`` (``JournalRowDetails.java:103-117``) for D-details: a REQUEST row's principal, and
    profileable only while the exchange buffer holds its exchange (D-profileable); an EXCEPTION row's group message and
    location while the store holds the group. Joined by the shown ids; the buffers' rows are masked already."""
    if decision.source == "http":
        exchanges = details.exchanges or {}
        held = None if decision.request_id is None else exchanges.get(decision.request_id)
        row["profileable"] = held is not None
        principal = None if held is None else held.get("principal")
        if isinstance(principal, str) and principal.strip():
            row["securedPrincipal"] = principal
    elif decision.source == "exception" and decision.group_id is not None and details.group_of is not None:
        _with_group(row, details.group_of(decision.group_id))
    return row


def _with_group(row: dict[str, Any], group: Mapping[str, Any] | None) -> None:
    """The group's message after the summary and its location as the detail; a blank message adds the location only."""
    if group is None:
        return
    message, location = group.get("message"), group.get("location")
    if isinstance(message, str) and message.strip():
        row["summary"], row["detail"] = f"{row['summary']}: {message}", location
    elif location is not None:
        row["detail"] = location


def _completed(
    row: dict[str, Any],
    journal: RuntimeJournal,
    feed: FeedEvent,
    decision: Decision,
    owner: str | None,
    requests: Mapping[str | None, Decided],
    selects: Mapping[str, Mapping[str, int]],
    settings: SharpitSettings,
) -> dict[str, Any]:
    """The row with its id, its parent and, on a REQUEST row, the N+1 flag."""
    row["id"] = _row_id(journal, feed, decision)
    row["parentId"] = _parent(decision, owner, requests)
    counts: Mapping[str, int] = selects.get(decision.request_id or "", {}) if decision.source == "http" else {}
    row["sqlNPlusOneSuspected"] = any(count >= settings.activity_n_plus_one_threshold for count in counts.values())
    return row


def _rendered(
    feed: FeedEvent,
    decision: Decision,
    context: RowContext,
    requests: Mapping[str | None, Decided],
    masked: _Masked,
) -> dict[str, Any] | None:
    """The row of one decided event; only an event that renders, and its EXCEPTION row's owner, is masked whole."""
    if not readable(decision, context.stamp):
        return None
    if decision.source == "exception" and (owner := requests.get(decision.request_id)) is not None:
        context = _with(context, owner=masked("http", owner[0].event))
    return render(decision, masked(decision.source, feed.event), context)
