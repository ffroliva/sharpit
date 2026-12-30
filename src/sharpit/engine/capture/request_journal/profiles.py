"""Selection, indexing, and top-level profile projection for request journal profiles."""

from __future__ import annotations

import functools
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine.capture.request_journal.dto import (
    DISABLED,
    DURABLE_ARCHIVE_UNAVAILABLE,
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
    opens_execution,
    orm_summary,
    resources_dto,
    route_comparison,
    safe_request_id,
    text_or_none,
    touched_resources,
    unavailable,
    unsampled_reason,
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


def panel_of(event: Mapping[str, object]) -> str | None:
    source = event.get("source")
    if source == "messaging":
        return _messaging_panel(event.get("broker"))
    return _SOURCE_PANELS.get(source) if isinstance(source, str) else None


def visible(event: Mapping[str, object], panel_enabled: Callable[[str], bool] | None) -> bool:
    if panel_enabled is None:
        return True
    panel = panel_of(event)
    if panel is None:
        return True
    try:
        return bool(panel_enabled(panel))
    except Exception:  # noqa: BLE001 - a failing panel predicate fails closed
        return False


def _links_by_trace(event: Mapping[str, object]) -> bool:
    return (
        event.get("source") == "ai"
        and event.get("requestId") is None
        and event.get("executionId") is None
        and text_or_none(event.get("traceId")) is not None
    )


class AiCallOwners:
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
    ai_owners: AiCallOwners,
    panel_enabled: Callable[[str], bool] | None,
) -> list[tuple[int, dict[str, object]]]:
    children: list[tuple[int, dict[str, object]]] = []
    seen: set[int] = set()
    for seq, event in entries:
        if event.get("source") == "gc":
            continue
        req = event.get("requestId")
        exe = event.get("executionId")
        is_direct = req == unit_id and event.get("source") != "http"
        is_exec = req is None and exe == unit_id and not opens_execution(event)
        if (is_direct or is_exec) and visible(event, panel_enabled) and seq not in seen:
            seen.add(seq)
            children.append((seq, event))
    for seq, event in ai_calls:
        if ai_owners.owner_of(event) == unit_id and seq not in seen:
            seen.add(seq)
            children.append((seq, event))
    return children


def _ordered_entries(
    records: Mapping[str, tuple[dict[str, object], ...]],
    sequences: Mapping[str, Sequence[int]],
) -> list[tuple[int, dict[str, object]]]:
    return sorted(
        (
            (seq, ev)
            for source, group in records.items()
            for seq, ev in zip(sequences.get(source, ()), group, strict=True)
        ),
        key=lambda pair: pair[0],
    )


def _index_entries(
    records: Mapping[str, tuple[dict[str, object], ...]],
    request_id: str,
    panel_enabled: Callable[[str], bool] | None,
    evicted_request_of: Callable[[str], bool] | None,
    sequences: Mapping[str, Sequence[int]],
) -> tuple[
    list[tuple[int, dict[str, object]]],
    dict[str, object] | None,
    list[tuple[int, dict[str, object]]],
    dict[tuple[str, int], dict[str, object]],
    AiCallOwners,
]:
    entries = _ordered_entries(records, sequences)
    anchor: dict[str, object] | None = None
    ai_calls: list[tuple[int, dict[str, object]]] = []
    collections: dict[tuple[str, int], dict[str, object]] = {}
    ai_owners = AiCallOwners(evicted_request_of)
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
            ev.get("requestId") is None and ev.get("executionId") == request_id and opens_execution(ev)
        ):
            anchor = ev
        elif _links_by_trace(ev) and visible(ev, panel_enabled):
            ai_calls.append((idx, ev))
    return entries, anchor, ai_calls, collections, ai_owners


NOT_SAMPLED_NOTE = (
    "Request sampling did not select this request: only its failed and slow work and its evidence were recorded, so "
    "the timeline and the touched resources are incomplete."
)


def _sampled(event: Mapping[str, object]) -> bool:
    return event.get("childrenSampled") is not False


def _append_notes(
    notes: list[str],
    *,
    sampled: bool,
    is_http: bool,
    usage: object,
    children: list[tuple[int, dict[str, object]]],
    status: Mapping[str, Any],
    horizon: int | None,
    start: int,
) -> None:
    if not sampled:
        notes.append(NOT_SAMPLED_NOTE)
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


def _build_timeline(
    children: list[tuple[int, dict[str, object]]],
    start: int,
    auth_seqs: set[int],
    masker: Masker,
) -> list[dict[str, Any]]:
    timed: list[tuple[dict[str, Any], int, int | None]] = []
    for seq, child in children:
        if child.get("source") == "authorization" and seq not in auth_seqs:
            continue
        if (item := timeline_item(child, start, masker)) is not None:
            timed.append((item, seq, sql_start_nanos(child)))
        timed.extend((flush, seq, sql_start_nanos(child)) for flush in orm_flushes(child, start))
    timed.sort(key=functools.cmp_to_key(compare_timed))
    return [t[0] for t in timed]


def _hidden_panel_reason(anchor: Mapping[str, object], safe_id: str | None) -> str:
    panel = panel_of(anchor)
    who = safe_id if safe_id is not None else "the request"
    return f"The {panel} panel is disabled or unavailable, so {who} is not shown."


def profile_from_events(
    status: Mapping[str, Any],
    records: Mapping[str, tuple[dict[str, object], ...]],
    horizon: int | None,
    request_id: str | None,
    *,
    masker: Masker | None = None,
    panel_enabled: Callable[[str], bool] | None = None,
    evicted_request_of: Callable[[str], bool] | None = None,
    sequences: Mapping[str, Sequence[int]],
    enabled: bool = True,
    unsampled: bool = False,
) -> dict[str, Any]:
    """Build ``RequestJournalProfileDto`` from already-masked journal events."""
    active_masker = masker or Masker(Exposure.MASKED, True)
    safe_id = safe_request_id(request_id, active_masker)
    if not enabled or not status.get("enabled", True):
        return unavailable(safe_id, DISABLED)
    if request_id is None or not request_id.strip():
        return unavailable(safe_id, "No request id was given.")
    entries, anchor, ai_calls, collections, ai_owners = _index_entries(
        records, request_id, panel_enabled, evicted_request_of, sequences
    )
    if anchor is None:
        if unsampled and visible({"source": "http"}, panel_enabled):
            return unavailable(safe_id, unsampled_reason(safe_id))
        return unavailable(safe_id, not_retained_reason(safe_id))
    if not visible(anchor, panel_enabled):
        return unavailable(safe_id, _hidden_panel_reason(anchor, safe_id))
    is_http = anchor.get("source") == "http"
    start = event_epoch_ms(anchor) or 0
    children = _select_children(request_id, entries, ai_calls, ai_owners, panel_enabled)
    notes: list[str] = []
    authorizations, auth_seqs = select_authorizations(children, start, active_masker, notes)
    timeline = _build_timeline(children, start, auth_seqs, active_masker)
    duration_micros = max(0, int_or(anchor.get("durationNanos"), 0)) // 1_000
    if is_http:
        usage = anchor.get("resources")
        route = http_route(anchor)
        route_label = route
        status_code = int_or_none(anchor.get("status"))
        # a negative sequence or a request that is not sampled: kept only because it failed or was slow, so it would
        # move the route's percentiles
        sample = [ev for seq, ev in entries if seq >= 0 and ev.get("source") == "http" and _sampled(ev)]
        comparison = route_comparison(route, duration_micros, sample)
    else:
        usage = None
        route_label = execution_label(anchor)
        status_code = None
        comparison = None
    _append_notes(
        notes,
        sampled=_sampled(anchor),
        is_http=is_http,
        usage=usage,
        children=children,
        status=status,
        horizon=horizon,
        start=start,
    )
    return {
        "available": True,
        "unavailableReason": None,
        "requestId": safe_id,
        "route": route_label,
        "startedAt": start,
        "durationMicros": duration_micros,
        "status": status_code,
        "resources": resources_dto(usage),
        "timeline": timeline,
        "gcPauses": gc_pauses(usage, collections, start),
        "routeComparison": comparison,
        "touched": touched_resources(children),
        "notes": notes,
        "orm": orm_summary(children),
        "handoffs": [],
        "lateHandoffs": None,
        "authorizations": authorizations,
        "baselineComparison": None,
    }


class RequestJournalProfiles:
    """Profiles requests retained by a ``RuntimeJournal`` (BootUI ``RequestJournalProfiles``)."""

    def __init__(
        self,
        journal: RuntimeJournal | None,
        panel_enabled: Callable[[str], bool] | None = None,
        masker: Masker | None = None,
    ) -> None:
        self.journal = journal
        self.panel_enabled = panel_enabled
        self.masker = masker or (journal.masker if journal is not None else Masker(Exposure.MASKED, True))

    def profile(self, request_id: str | None) -> dict[str, Any]:
        """Return ``RequestJournalProfileDto`` for ``request_id``, or an unavailable reason."""
        if self.journal is None:
            return unavailable(safe_request_id(request_id, self.masker), DISABLED)
        status, records, horizon, evicted_traces, sequences = self.journal.request_profile_view(request_id or "")
        return profile_from_events(
            status,
            records,
            horizon,
            request_id,
            masker=self.masker,
            panel_enabled=self.panel_enabled,
            evicted_request_of=evicted_traces.__contains__,
            sequences=sequences,
            enabled=True,
            unsampled=self.journal.was_unsampled(request_id),
        )


_JAVA_NON_BREAKING_SPACES = frozenset("\u00a0\u2007\u202f")


def _is_java_whitespace(ch: str) -> bool:
    if ch in _JAVA_NON_BREAKING_SPACES:
        return False
    return ch in "\t\n\x0b\f\r\x1c\x1d\x1e\x1f" or unicodedata.category(ch) in ("Zs", "Zl", "Zp")


def has_text(value: str | None) -> bool:
    """Match Java ``value != null && !value.isBlank()`` (``Character.isWhitespace``)."""
    return value is not None and any(not _is_java_whitespace(ch) for ch in value)


def panel_enabled_of(ctx: SharpitContext) -> Callable[[str], bool]:
    """Whether a panel is enabled in ``ctx``'s settings; an id with no settings entry reads as enabled."""
    panels = ctx.settings.panels

    def enabled(panel_id: str) -> bool:
        panel = panels.get(panel_id)
        return True if panel is None else panel.enabled

    return enabled


def request_journal_profile(
    ctx: SharpitContext,
    request_id: str,
    *,
    namespace: str | None = None,
    application: str | None = None,
    run: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    """Serve ``GET /activity/request/{id}/journal`` from ``ctx.capture.journal``."""
    if any(has_text(value) for value in (namespace, application, run, instance)):
        return unavailable(safe_request_id(request_id, ctx.masker), DURABLE_ARCHIVE_UNAVAILABLE)

    return RequestJournalProfiles(
        ctx.capture.journal,
        panel_enabled=panel_enabled_of(ctx),
        masker=ctx.masker,
    ).profile(request_id)
