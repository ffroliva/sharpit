"""Selection, indexing, and top-level profile projection for request journal profiles."""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine.capture.request_journal.dto import (
    DEFAULT_MAX_HANDOFF_MILLIS,
    DISABLED,
    EVICTION_NOTE,
    TOLERANCE_MILLIS,
    event_epoch_ms,
    execution_label,
    gc_pauses,
    http_route,
    int_or,
    int_or_none,
    is_sql_executed,
    not_retained_reason,
    orm_summary,
    resources_dto,
    route_comparison,
    safe_request_id,
    text_or_none,
    touched_resources,
    unavailable,
)
from sharpit.engine.capture.request_journal.timeline import (
    compare_timed,
    orm_flushes,
    select_authorizations,
    sql_start_nanos,
    timeline_item,
)
from sharpit.engine.masking import Exposure, Masker

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.context import SharpitContext

_SOURCE_PANELS: Mapping[str, str] = {
    "http": "http-exchanges",
    "sql": "sql-trace",
    "connection": "sql-trace",
    "transaction": "transactions",
    "exception": "exceptions",
    "agent.caught-exceptions": "exceptions",
    "security": "security-logs",
    "authorization": "security-logs",
    "cache": "cache",
    "scheduled": "scheduled",
    "log": "log-tail",
    "mail": "email",
    "ai": "ai",
    "orm": "sqlalchemy-statistics",
    "agent.executors": "java-agent",
    "websocket": "websockets",
    "rest-client": "rest-client-trace",
    "fault-tolerance": "fault-tolerance",
    "processes": "side-effects",
    "files": "side-effects",
}


def _messaging_panel(broker: object) -> str:
    if broker == "jms":
        return "jms"
    return "rabbitmq" if broker == "rabbitmq" else "kafka"


def _panel_of(event: Mapping[str, object]) -> str | None:
    source = event.get("source")
    if source == "messaging":
        return _messaging_panel(event.get("broker"))
    return _SOURCE_PANELS.get(source) if isinstance(source, str) else None


def _visible(event: Mapping[str, object], panel_enabled: Callable[[str], bool] | None) -> bool:
    if panel_enabled is None:
        return True
    panel = _panel_of(event)
    if panel is None:
        return True
    try:
        return bool(panel_enabled(panel))
    except Exception:  # noqa: BLE001 - a failing panel predicate fails closed
        return False


def _opens_execution(event: Mapping[str, object]) -> bool:
    source = event.get("source")
    if source == "scheduled":
        return True
    if source == "messaging":
        return not event.get("sent")
    if source == "websocket":
        return bool(event.get("inbound")) and event.get("kind") == "MESSAGE"
    return False


def _links_by_trace(event: Mapping[str, object]) -> bool:
    return (
        event.get("source") == "ai"
        and event.get("requestId") is None
        and event.get("executionId") is None
        and text_or_none(event.get("traceId")) is not None
    )


class _AiCallOwners:
    """Port of BootUI ``AiCallOwners``."""

    def __init__(self, evicted_request_of: Callable[[str], bool] | None) -> None:
        self._windows_by_trace: dict[str, list[tuple[str, int, int]]] = {}
        self._evicted = evicted_request_of

    def learn(self, event: Mapping[str, object]) -> None:
        if event.get("source") != "http":
            return
        req_id = text_or_none(event.get("requestId"))
        trace_id = text_or_none(event.get("traceId"))
        if req_id is None or trace_id is None:
            return
        start = event_epoch_ms(event) or 0
        nanos = int_or(event.get("durationNanos"), 0)
        end = start if nanos <= 0 else start + (nanos + 999_999) // 1_000_000
        self._windows_by_trace.setdefault(trace_id, []).append((req_id, start, end))

    def owner_of(self, event: Mapping[str, object]) -> str | None:
        if (req_id := text_or_none(event.get("requestId"))) is not None:
            return req_id
        if not _links_by_trace(event):
            return None
        trace_id = text_or_none(event.get("traceId"))
        if trace_id is None or self._is_evicted(trace_id):
            return None
        windows = self._windows_by_trace.get(trace_id)
        if not windows:
            return None
        epoch_ms = event_epoch_ms(event)
        if epoch_ms is None:
            return windows[0][0] if len(windows) == 1 else None
        return self._unique_owner(windows, epoch_ms)

    @staticmethod
    def _unique_owner(windows: list[tuple[str, int, int]], epoch_ms: int) -> str | None:
        owner: str | None = None
        for req_id, start, end in windows:
            if start - TOLERANCE_MILLIS <= epoch_ms <= end + TOLERANCE_MILLIS:
                if owner is not None:
                    return None
                owner = req_id
        return owner

    def _is_evicted(self, trace_id: str) -> bool:
        if self._evicted is None:
            return False
        try:
            return bool(self._evicted(trace_id))
        except Exception:  # noqa: BLE001 - fail closed
            return True


def _select_children(
    unit_id: str,
    entries: list[tuple[int, dict[str, object]]],
    ai_calls: list[tuple[int, dict[str, object]]],
    ai_owners: _AiCallOwners,
    panel_enabled: Callable[[str], bool] | None,
) -> tuple[list[tuple[int, dict[str, object]]], int]:
    children: list[tuple[int, dict[str, object]]] = []
    seen: set[int] = set()
    for seq, event in entries:
        if event.get("source") == "gc":
            continue
        req = event.get("requestId")
        exe = event.get("executionId")
        is_direct = req == unit_id and event.get("source") != "http"
        is_exec = req is None and exe == unit_id and not _opens_execution(event)
        if (is_direct or is_exec) and _visible(event, panel_enabled) and seq not in seen:
            seen.add(seq)
            children.append((seq, event))
    for seq, event in ai_calls:
        if ai_owners.owner_of(event) == unit_id and seq not in seen:
            seen.add(seq)
            children.append((seq, event))
    return children, 0


def _index_entries(
    records: Mapping[str, tuple[dict[str, object], ...]],
    request_id: str,
    panel_enabled: Callable[[str], bool] | None,
    evicted_request_of: Callable[[str], bool] | None,
) -> tuple[
    list[tuple[int, dict[str, object]]],
    dict[str, object] | None,
    list[tuple[int, dict[str, object]]],
    dict[tuple[str, int], dict[str, object]],
    _AiCallOwners,
]:
    entries: list[tuple[int, dict[str, object]]] = []
    seq = 0
    for source in sorted(records):
        for ev in records[source]:
            entries.append((seq, ev))
            seq += 1
    anchor: dict[str, object] | None = None
    ai_calls: list[tuple[int, dict[str, object]]] = []
    collections: dict[tuple[str, int], dict[str, object]] = {}
    ai_owners = _AiCallOwners(evicted_request_of)
    for idx, ev in entries:
        ai_owners.learn(ev)
        src = ev.get("source")
        if (
            src == "gc"
            and (col := text_or_none(ev.get("collector")))
            and (gc_id := int_or_none(ev.get("gcId"))) is not None
        ):
            collections[(col, gc_id)] = ev
        elif (ev.get("requestId") == request_id and src == "http") or (
            ev.get("requestId") is None and ev.get("executionId") == request_id and _opens_execution(ev)
        ):
            anchor = ev
        elif _links_by_trace(ev) and _visible(ev, panel_enabled):
            ai_calls.append((idx, ev))
    return entries, anchor, ai_calls, collections, ai_owners


def _append_notes(
    notes: list[str],
    *,
    is_http: bool,
    usage: object,
    children: list[tuple[int, dict[str, object]]],
    status: Mapping[str, Any],
    horizon: int | None,
    start: int,
) -> None:
    if any(ev.get("source") == "sql" and not is_sql_executed(ev) for _, ev in children):
        notes.append("Unverified SQL captures do not establish execution, database time, or touched tables.")
    if not is_http:
        notes.append("CPU, allocation, and GC pauses are not measured for this execution.")
    elif usage is None:
        notes.append(
            "CPU time, memory, and GC pauses are not measured: the runtime journal does not record the"
            " resources source (SHARPIT_RUNTIME_JOURNAL_SOURCES)."
        )
    elif isinstance(usage, Mapping) and cast("Mapping[str, object]", usage).get("gcPauseRangesTruncated"):
        notes.append("More collections completed during this request than it keeps, so its GC pause count is a floor.")
    evicted = int_or(status.get("evictedEvents"), 0)
    oldest = int_or_none(status.get("oldestRetainedAt"))
    if (evicted > 0 and oldest is not None and oldest > start) or (horizon is not None and start <= horizon):
        notes.append(EVICTION_NOTE)


def profile_from_events(
    status: Mapping[str, Any],
    records: Mapping[str, tuple[dict[str, object], ...]],
    horizon: int | None,
    request_id: str | None,
    *,
    masker: Masker | None = None,
    panel_enabled: Callable[[str], bool] | None = None,
    slow_threshold_ms: int = 1_000,
    n_plus_one_threshold: int = 5,
    evicted_request_of: Callable[[str], bool] | None = None,
    max_handoff_millis: int = DEFAULT_MAX_HANDOFF_MILLIS,
    enabled: bool = True,
) -> dict[str, Any]:
    """Build ``RequestJournalProfileDto`` from already-masked journal events."""
    del slow_threshold_ms, n_plus_one_threshold, max_handoff_millis
    active_masker = masker or Masker(Exposure.MASKED, True)
    safe_id = safe_request_id(request_id, active_masker)
    if not enabled or not status.get("enabled", True):
        return unavailable(safe_id, DISABLED)
    if request_id is None or not request_id.strip():
        return unavailable(safe_id, "No request id was given.")
    entries, anchor, ai_calls, collections, ai_owners = _index_entries(
        records, request_id, panel_enabled, evicted_request_of
    )
    if anchor is None:
        return unavailable(safe_id, not_retained_reason(safe_id))
    if not _visible(anchor, panel_enabled):
        panel = _panel_of(anchor)
        who = safe_id if safe_id is not None else "the request"
        return unavailable(safe_id, f"The {panel} panel is disabled or unavailable, so {who} is not shown.")
    is_http = anchor.get("source") == "http"
    start = event_epoch_ms(anchor) or 0
    children, late = _select_children(request_id, entries, ai_calls, ai_owners, panel_enabled)
    notes: list[str] = []
    authorizations, auth_seqs = select_authorizations(children, start, active_masker, notes)
    timed: list[tuple[dict[str, Any], int, int | None]] = []
    for seq, child in children:
        if child.get("source") == "authorization" and seq not in auth_seqs:
            continue
        if (item := timeline_item(child, start, active_masker)) is not None:
            timed.append((item, seq, sql_start_nanos(child)))
        timed.extend((flush, seq, sql_start_nanos(child)) for flush in orm_flushes(child, start))
    timed.sort(key=functools.cmp_to_key(compare_timed))
    usage = anchor.get("resources") if is_http else None
    _append_notes(notes, is_http=is_http, usage=usage, children=children, status=status, horizon=horizon, start=start)
    duration_micros = max(0, int_or(anchor.get("durationNanos"), 0)) // 1_000
    route = http_route(anchor) if is_http else None
    return {
        "available": True,
        "unavailableReason": None,
        "requestId": safe_id,
        "route": route if is_http else execution_label(anchor),
        "startedAt": start,
        "durationMicros": duration_micros,
        "status": int_or_none(anchor.get("status")) if is_http else None,
        "resources": resources_dto(usage),
        "timeline": [t[0] for t in timed],
        "gcPauses": gc_pauses(usage, collections, start),
        "routeComparison": route_comparison(route, duration_micros, records.get("http", ())) if is_http else None,
        "touched": touched_resources(children),
        "notes": notes,
        "orm": orm_summary(children),
        "handoffs": [],
        "lateHandoffs": None if late == 0 else late,
        "authorizations": authorizations,
        "baselineComparison": None,
    }


class RequestJournalProfiles:
    """Profiles requests retained by a ``RuntimeJournal`` (BootUI ``RequestJournalProfiles``)."""

    def __init__(
        self,
        journal: RuntimeJournal | None,
        slow_threshold_ms: int = 1_000,
        n_plus_one_threshold: int = 5,
        panel_enabled: Callable[[str], bool] | None = None,
        masker: Masker | None = None,
        *,
        max_handoff_millis: int = DEFAULT_MAX_HANDOFF_MILLIS,
    ) -> None:
        self.journal = journal
        self.slow_threshold_ms = slow_threshold_ms
        self.n_plus_one_threshold = n_plus_one_threshold
        self.panel_enabled = panel_enabled
        self.masker = masker or (journal.masker if journal is not None else Masker(Exposure.MASKED, True))
        self.max_handoff_millis = max_handoff_millis

    def profile(self, request_id: str | None) -> dict[str, Any]:
        """Return ``RequestJournalProfileDto`` for ``request_id``, or an unavailable reason."""
        if self.journal is None:
            return unavailable(safe_request_id(request_id, self.masker), DISABLED)
        if request_id is None or not request_id.strip():
            return unavailable(safe_request_id(request_id, self.masker), "No request id was given.")
        status, records, horizon, evicted_traces = self.journal.request_profile_view(request_id)
        return profile_from_events(
            status,
            records,
            horizon,
            request_id,
            masker=self.masker,
            panel_enabled=self.panel_enabled,
            slow_threshold_ms=self.slow_threshold_ms,
            n_plus_one_threshold=self.n_plus_one_threshold,
            evicted_request_of=evicted_traces.__contains__,
            max_handoff_millis=self.max_handoff_millis,
            enabled=True,
        )


def request_journal_profile(ctx: SharpitContext, request_id: str) -> dict[str, Any]:
    """Serve ``GET /activity/request/{id}/journal`` from ``ctx.capture.journal``."""
    panels = ctx.settings.panels

    def _panel_enabled(panel_id: str) -> bool:
        panel = panels.get(panel_id)
        return True if panel is None else panel.enabled

    return RequestJournalProfiles(
        ctx.capture.journal,
        slow_threshold_ms=ctx.settings.activity_request_slow_threshold_ms,
        n_plus_one_threshold=ctx.settings.activity_n_plus_one_threshold,
        panel_enabled=_panel_enabled,
        masker=ctx.masker,
    ).profile(request_id)
