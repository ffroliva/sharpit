"""DTO constructors, sanitizing helpers, and summary projections for request journal profiles."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any, cast

from sharpit.engine.capture.journal_events import http_route, text_or_none
from sharpit.engine.capture.journal_events import opens_execution as opens_execution
from sharpit.engine.capture.request_journal.sql_tables import sql_tables
from sharpit.engine.masking import Masker

MINIMUM_ROUTE_REQUESTS = 5
MAX_GC_PAUSES = 64
MAX_TOUCHED = 50
MAX_AUTHORIZATIONS = 50
MAX_SUMMARY = 160
TOLERANCE_MILLIS = 2

DISABLED = "Live Activity reads the runtime journal, which is disabled (SHARPIT_RUNTIME_JOURNAL_ENABLED=false)."
DURABLE_ARCHIVE_UNAVAILABLE = "Durable journal archive settings are unavailable"
EVICTION_NOTE = (
    "The journal has evicted events from before this request completed, so some of its work may be missing from"
    " the timeline."
)

DTO_KEYS = (
    "available",
    "unavailableReason",
    "requestId",
    "route",
    "startedAt",
    "durationMicros",
    "status",
    "resources",
    "timeline",
    "gcPauses",
    "routeComparison",
    "touched",
    "notes",
    "orm",
    "handoffs",
    "lateHandoffs",
    "authorizations",
    "baselineComparison",
)


def int_or_none(value: object) -> int | None:
    """Return ``value`` if it is a non-bool ``int``, else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def int_or(value: object, default: int = 0) -> int:
    """Return ``value`` if it is a non-bool ``int``, else ``default``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def truncate_summary(text: str, cap: int = MAX_SUMMARY) -> str:
    """Truncate ``text`` to ``cap`` characters, appending ``…`` when shortened."""
    return text if len(text) <= cap else text[:cap] + "…"


def safe_request_id(request_id: str | None, masker: Masker) -> str | None:
    """Strip control chars, mask via ``masker.mask_text``, and cap at 64 chars with ellipsis."""
    if request_id is None:
        return None
    stripped = "".join(ch for ch in request_id if unicodedata.category(ch) != "Cc")
    masked = masker.mask_text(stripped)
    if masked is None:
        return None
    return masked if len(masked) <= 64 else masked[:64] + "…"


def not_retained_reason(request_id: str | None) -> str:
    """Why the journal has no profile for ``request_id``."""
    suffix = " (it may have been evicted or its source panel is disabled)."
    if request_id is None:
        return "The runtime journal does not retain a visible completed request" + suffix
    return f"The runtime journal does not retain a visible completed request or execution {request_id}{suffix}"


def unsampled_reason(request_id: str | None) -> str:
    """Why the journal has no profile for a request that adaptive sampling left out."""
    if request_id is None:
        return "The runtime journal did not record this request because adaptive sampling left it out."
    return f"The runtime journal did not record request {request_id} because adaptive sampling left it out."


def not_retained(profile: Mapping[str, Any] | None, request_id: str | None) -> bool:
    """Whether ``profile`` reports that ``request_id`` is not retained."""
    return (
        profile is not None
        and not profile.get("available")
        and profile.get("unavailableReason") == not_retained_reason(request_id)
    )


def unavailable(request_id: str | None, reason: str) -> dict[str, Any]:
    """``RequestJournalProfileDto.unavailable`` with every key emitted."""
    return {
        "available": False,
        "unavailableReason": reason,
        "requestId": request_id,
        "route": None,
        "startedAt": None,
        "durationMicros": None,
        "status": None,
        "resources": None,
        "timeline": [],
        "gcPauses": [],
        "routeComparison": None,
        "touched": {
            "tables": [],
            "dataSources": [],
            "transactions": [],
            "caches": [],
            "messages": [],
            "restCalls": [],
            "logTemplates": [],
            "models": [],
        },
        "notes": [],
        "orm": None,
        "handoffs": [],
        "lateHandoffs": None,
        "authorizations": [],
        "baselineComparison": None,
    }


def event_epoch_ms(event: Mapping[str, object]) -> int | None:
    """Return the event start timestamp in epoch milliseconds."""
    ms = int_or_none(event.get("epochMillis"))
    return ms if ms is not None else int_or_none(event.get("startedAt"))


def is_sql_executed(event: Mapping[str, object]) -> bool:
    """Whether a SQL journal event represents an observed execution."""
    if event.get("executed") is False:
        return False
    prov = event.get("provenance")
    return prov in (None, "EXECUTION")


def orm_summary(children: list[tuple[int, dict[str, object]]]) -> dict[str, Any] | None:
    """Aggregate ORM session counters across ``children`` into ``RequestOrmDto``. A sum is null once a session does not
    know its part: a number would read as the whole."""
    sessions = [event for _, event in children if event.get("source") == "orm"]
    if not sessions:
        return None

    def total(key: str, absent: int | None = 0) -> int | None:
        values = [event.get(key, absent) for event in sessions]
        return None if None in values else sum(max(0, int_or(value, 0)) for value in values)

    def micros(key: str) -> int | None:
        nanos = total(key)
        return None if nanos is None else nanos // 1_000

    sizes = [size for event in sessions if (size := int_or(event.get("entitiesInContext"), -1)) >= 0]
    return {
        "sessions": len(sessions),
        "statementsIncomplete": any(event.get("statementsIncomplete") is True for event in sessions),
        "statements": total("statements"),
        "statementMicros": micros("statementNanos"),
        "connectionAcquisitions": total("connectionAcquisitions"),
        "flushes": total("flushes"),
        "autoFlushes": total("partialFlushes"),
        "unknownFlushes": total("unknownFlushes"),
        "flushMicros": micros("flushNanos"),
        "autoFlushMicros": micros("partialFlushNanos"),
        "unknownFlushMicros": micros("unknownFlushNanos"),
        "dirtyEntities": total("dirtyEntities"),
        "entitiesInContext": max(sizes, default=None),
        "entitiesLowerBound": any(event.get("entitiesLowerBound") is True for event in sessions),
        "l2Hits": total("l2Hits", None),
        "l2Misses": total("l2Misses", None),
        "l2Puts": total("l2Puts", None),
    }


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else None


def resources_dto(raw_usage: object) -> dict[str, Any] | None:
    """Build ``RequestResourcesDto`` from a raw ``resources`` payload."""
    usage = _as_mapping(raw_usage)
    if usage is None:
        return None
    return {
        "availability": usage.get("availability"),
        "unmeasuredReason": usage.get("unmeasuredReason"),
        "cpuNanos": int_or(usage.get("cpuNanos"), 0),
        "allocatedBytes": int_or(usage.get("allocatedBytes"), 0),
        "segments": int_or(usage.get("segments"), 0),
        "unmeasuredSegments": int_or(usage.get("unmeasuredSegments"), 0),
        "gcPauses": int_or(usage.get("gcPauses"), 0),
        "gcPausesTruncated": bool(usage.get("gcPauseRangesTruncated")),
    }


def _gc_pause_item(
    collector: str,
    gc_id: int,
    gc_event: Mapping[str, object] | None,
    request_start: int,
) -> dict[str, Any]:
    if gc_event is None:
        return {
            "collector": collector,
            "gcId": gc_id,
            "retained": False,
            "offsetMillis": None,
            "pauseMillis": None,
            "cause": None,
        }
    ev_ms = event_epoch_ms(gc_event) or request_start
    return {
        "collector": collector,
        "gcId": gc_id,
        "retained": True,
        "offsetMillis": ev_ms - request_start,
        "pauseMillis": max(0, int_or(gc_event.get("durationNanos"), 0)) // 1_000_000,
        "cause": text_or_none(gc_event.get("cause")),
    }


def gc_pauses(
    raw_usage: object, collections: dict[tuple[str, int], dict[str, object]], request_start: int
) -> list[dict[str, Any]]:
    """Build bounded ``RequestGcPauseDto`` items from ``gcPauseRanges`` and GC events."""
    usage = _as_mapping(raw_usage)
    if usage is None:
        return []
    ranges = usage.get("gcPauseRanges")
    if not isinstance(ranges, list | tuple):
        return []
    pauses: list[dict[str, Any]] = []
    for raw_rng in cast("Iterable[object]", ranges):
        rng = _as_mapping(raw_rng)
        if rng is None:
            continue
        collector = str(rng.get("collector") or "")
        after_id = int_or(rng.get("afterId"), 0)
        last_id = int_or(rng.get("lastId"), 0)
        for gc_id in range(after_id + 1, last_id + 1):
            if len(pauses) >= MAX_GC_PAUSES:
                return pauses
            pauses.append(_gc_pause_item(collector, gc_id, collections.get((collector, gc_id)), request_start))
    return pauses


def _percentile(sorted_values: list[int], p: int) -> int | None:
    if not sorted_values:
        return None
    rank = math.ceil(p / 100.0 * len(sorted_values))
    return sorted_values[min(len(sorted_values) - 1, max(0, rank - 1))]


def route_comparison(
    route: str | None, duration_micros: int, http_events: Iterable[Mapping[str, object]]
) -> dict[str, Any] | None:
    """Build ``RouteComparisonDto`` across the ``http_events`` sharing ``route``; None when there is none."""
    if route is None:
        return None
    durations = sorted(
        max(0, int_or(ev.get("durationNanos"), 0)) // 1_000 for ev in http_events if http_route(ev) == route
    )
    if not durations:
        return None
    p50 = _percentile(durations, 50)
    p95 = _percentile(durations, 95)
    standing: str | None = None
    if len(durations) >= MINIMUM_ROUTE_REQUESTS and p50 is not None and p95 is not None:
        if duration_micros > p95:
            standing = "ABOVE_P95"
        elif duration_micros > p50:
            standing = "ABOVE_P50"
        else:
            standing = "AT_OR_BELOW_P50"
    return {
        "route": route,
        "requests": len(durations),
        "p50Micros": p50,
        "p95Micros": p95,
        "durationMicros": duration_micros,
        "standing": standing,
        "minimumRequests": MINIMUM_ROUTE_REQUESTS,
    }


def _add_touched(bucket: list[str], seen: set[str], value: str | None) -> None:
    if value is not None and value.strip() and value not in seen and len(bucket) < MAX_TOUCHED:
        seen.add(value)
        bucket.append(value)


def transaction_outcome(ev: Mapping[str, object]) -> str:
    """The outcome a transaction event shows in the request profile's touched list and timeline."""
    if not ev.get("begun", True):
        return "begin failed"
    if ev.get("rolledBack"):
        return "rolled back"
    if int_or(ev.get("durationNanos"), 0) < 0:  # an evicted or still-open transaction has no recorded end
        return "outcome unknown"
    return "committed"


def _record_touched_db(buckets: dict[str, list[str]], seen: dict[str, set[str]], ev: Mapping[str, object]) -> None:
    src = ev.get("source")
    if src == "sql" and is_sql_executed(ev):
        for tbl in sql_tables(text_or_none(ev.get("sql"))):
            _add_touched(buckets["tables"], seen["tables"], tbl)
        _add_touched(buckets["dataSources"], seen["dataSources"], text_or_none(ev.get("dataSource")))
    elif src == "connection":
        _add_touched(buckets["dataSources"], seen["dataSources"], text_or_none(ev.get("dataSource")))
    elif src == "transaction" and (method := text_or_none(ev.get("method"))):
        _add_touched(buckets["transactions"], seen["transactions"], f"{method} ({transaction_outcome(ev)})")


def _record_touched_other(buckets: dict[str, list[str]], seen: dict[str, set[str]], ev: Mapping[str, object]) -> None:
    src = ev.get("source")
    if src == "cache" and (cname := text_or_none(ev.get("cacheName"))):
        _add_touched(buckets["caches"], seen["caches"], f"{cname} ({ev.get('operation')})")
    elif src == "messaging" and ev.get("sent") and (dest := text_or_none(ev.get("destination"))):
        _add_touched(buckets["messages"], seen["messages"], f"{dest} ({ev.get('broker')})")
    elif src == "rest-client":
        _add_touched(buckets["restCalls"], seen["restCalls"], text_or_none(ev.get("authority")))
    elif src == "log":
        _add_touched(buckets["logTemplates"], seen["logTemplates"], text_or_none(ev.get("template")))
    elif src == "ai" and (model := text_or_none(ev.get("model"))) and model.strip():
        prov = text_or_none(ev.get("provider"))
        _add_touched(buckets["models"], seen["models"], model if prov is None else f"{model} ({prov})")


def touched_resources(children: list[tuple[int, dict[str, object]]]) -> dict[str, list[str]]:
    """Build ``TouchedResourcesDto`` from selected child events."""
    keys = ("tables", "dataSources", "transactions", "caches", "messages", "restCalls", "logTemplates", "models")
    buckets: dict[str, list[str]] = {k: [] for k in keys}
    seen: dict[str, set[str]] = {k: set() for k in keys}
    for _, ev in children:
        _record_touched_db(buckets, seen, ev)
        _record_touched_other(buckets, seen, ev)
    return buckets


def execution_label(event: Mapping[str, object]) -> str:
    """Display label for a non-HTTP anchor execution."""
    source = event.get("source")
    if source == "scheduled":
        return "Scheduled: " + (text_or_none(event.get("task")) or "task")
    if source == "websocket":
        target = (
            event.get("destination")
            if event.get("destination") is not None
            else (text_or_none(event.get("endpoint")) or "message")
        )
        return f"WebSocket: {target}"
    return "Message: " + (text_or_none(event.get("destination")) or "consumer")
