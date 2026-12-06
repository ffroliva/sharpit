"""DTO constructors, sanitizing helpers, and summary projections for request journal profiles."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any, cast

from sharpit.engine.capture.routes import route_of
from sharpit.engine.masking import Masker

MINIMUM_ROUTE_REQUESTS = 5
MAX_GC_PAUSES = 64
MAX_TOUCHED = 50
MAX_AUTHORIZATIONS = 50
MAX_TABLES = 16
MAX_SUMMARY = 160
TOLERANCE_MILLIS = 2
DEFAULT_MAX_HANDOFF_MILLIS = 300_000

DISABLED = "Live Activity reads the runtime journal, which is disabled (SHARPIT_RUNTIME_JOURNAL_ENABLED=false)."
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

_IDENTIFIER = (
    r"(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])"
    r"(?:\s*\.\s*(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\]))*"
)
_TABLE_RE = re.compile(rf"\b(?:from|join|into|update)\s+({_IDENTIFIER})", re.IGNORECASE)
_NOT_TABLES = frozenset({"select", "lateral", "unnest", "values", "only", "dual"})
_UNQUOTE_RE = re.compile(r'["`\[\]\s]')


def int_or_none(value: object) -> int | None:
    """Return ``value`` if it is a non-bool ``int``, else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def int_or(value: object, default: int = 0) -> int:
    """Return ``value`` if it is a non-bool ``int``, else ``default``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def text_or_none(value: object) -> str | None:
    """Return ``value`` if it is a non-empty ``str``, else ``None``."""
    return value if isinstance(value, str) and value else None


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


def http_route(event: Mapping[str, object]) -> str | None:
    """Return the normalized ``METHOD /route`` label for an HTTP event."""
    route = text_or_none(event.get("route"))
    if route is not None and route.strip():
        return route.strip()
    if any(isinstance(event.get(k), str) for k in ("method", "path", "routeTemplate")):
        method = str(event.get("method") or "UNKNOWN").strip().upper()
        raw_tpl = event.get("routeTemplate")
        template = raw_tpl if isinstance(raw_tpl, str) else None
        raw_path = event.get("path")
        path = raw_path if isinstance(raw_path, str) else "/"
        label, _ = route_of(template, path)
        return f"{method} {label}"
    return None


def _skip_quoted(sql: str, index: int, closing: str) -> int:
    cursor = index + 1
    length = len(sql)
    while cursor < length:
        ch = sql[cursor]
        if ch == "\\" and closing == "'" and cursor + 1 < length:
            cursor += 2
            continue
        if ch == closing:
            if cursor + 1 < length and sql[cursor + 1] == closing:
                cursor += 2
                continue
            return cursor + 1
        cursor += 1
    return length


def _dollar_quote_end(sql: str, index: int) -> int:
    if index > 0 and (sql[index - 1].isalnum() or sql[index - 1] in "_$"):
        return -1
    cursor = index + 1
    length = len(sql)
    while cursor < length:
        ch = sql[cursor]
        if ch == "$":
            tag = sql[index : cursor + 1]
            end = sql.find(tag, cursor + 1)
            return length if end < 0 else end + len(tag)
        if not (ch.isalpha() or ch == "_" or (cursor > index + 1 and ch.isdigit())):
            return -1
        cursor += 1
    return -1


def _skip_comment(sql: str, index: int) -> int | None:
    if sql.startswith("--", index):
        nl = sql.find("\n", index + 2)
        return len(sql) if nl < 0 else nl
    if sql.startswith("/*", index):
        end = sql.find("*/", index + 2)
        return len(sql) if end < 0 else end + 2
    return None


def _read_word(sql: str, index: int) -> tuple[str, int]:
    end = index + 1
    length = len(sql)
    while end < length and (ord(sql[end]) >= 128 or sql[end].isalnum() or sql[end] in "_$"):
        end += 1
    return sql[index:end], end


def _strip_literals_and_comments(sql: str) -> str:
    out: list[str] = []
    index = 0
    length = len(sql)
    expected = False
    continues = False
    while index < length:
        if (skip := _skip_comment(sql, index)) is not None:
            index = skip
            if out and out[-1] != " ":
                out.append(" ")
            continue
        ch = sql[index]
        dollar_end = _dollar_quote_end(sql, index) if ch == "$" else -1
        if ch == "'" or dollar_end >= 0:
            index = _skip_quoted(sql, index, "'") if ch == "'" else dollar_end
            out.append("?")
            expected = continues = False
        elif ch == '"':
            end = _skip_quoted(sql, index, '"')
            prev = next((c for c in reversed(out) if not c.isspace()), "")
            keep = expected or (continues and prev == ".")
            out.append(sql[index:end] if keep else "?")
            index = end
            expected, continues = False, keep
        elif ch in ("`", "["):
            end = _skip_quoted(sql, index, "]" if ch == "[" else ch)
            out.append(sql[index:end])
            index = end
            expected, continues = False, True
        elif ord(ch) >= 128 or ch.isalnum() or ch in "_$":
            word, index = _read_word(sql, index)
            out.append(word)
            is_kw = word.lower() in {"from", "join", "into", "update"}
            expected, continues = is_kw, (expected and not is_kw)
        else:
            out.append(ch)
            if not ch.isspace() and ch != ".":
                expected = continues = False
            index += 1
    return "".join(out)


def sql_tables(sql: str | None) -> list[str]:
    """Extract distinct referenced table names from ``sql``, bounded by ``MAX_TABLES``."""
    if not sql or not sql.strip():
        return []
    tables: list[str] = []
    seen: set[str] = set()
    for match in _TABLE_RE.finditer(_strip_literals_and_comments(sql)):
        if len(tables) >= MAX_TABLES:
            break
        table = _UNQUOTE_RE.sub("", match.group(1)).lower()
        if table and table not in _NOT_TABLES and table not in seen:
            seen.add(table)
            tables.append(table)
    return tables


def is_sql_executed(event: Mapping[str, object]) -> bool:
    """Whether a SQL journal event represents an observed execution."""
    if event.get("executed") is False:
        return False
    prov = event.get("provenance")
    return prov in (None, "EXECUTION")


def orm_summary(children: list[tuple[int, dict[str, object]]]) -> dict[str, Any] | None:
    """Aggregate ORM session counters across ``children`` into ``RequestOrmDto``."""
    sessions = 0
    totals = [0] * 11
    entities = -1
    for _, ev in children:
        if ev.get("source") != "orm":
            continue
        sessions += 1
        totals[0] += int_or(ev.get("statements"), 0)
        totals[1] += max(0, int_or(ev.get("statementNanos"), 0))
        totals[2] += int_or(ev.get("connectionAcquisitions"), 0)
        totals[3] += int_or(ev.get("flushes"), 0)
        totals[4] += int_or(ev.get("partialFlushes"), 0)
        totals[5] += max(0, int_or(ev.get("flushNanos"), 0))
        totals[6] += max(0, int_or(ev.get("partialFlushNanos"), 0))
        totals[7] += int_or(ev.get("dirtyEntities"), 0)
        entities = max(entities, int_or(ev.get("entitiesInContext"), -1))
        totals[8] += int_or(ev.get("l2Hits"), 0)
        totals[9] += int_or(ev.get("l2Misses"), 0)
        totals[10] += int_or(ev.get("l2Puts"), 0)
    if sessions == 0:
        return None
    return {
        "sessions": sessions,
        "statements": totals[0],
        "statementMicros": totals[1] // 1_000,
        "connectionAcquisitions": totals[2],
        "flushes": totals[3],
        "autoFlushes": totals[4],
        "flushMicros": totals[5] // 1_000,
        "autoFlushMicros": totals[6] // 1_000,
        "dirtyEntities": totals[7],
        "entitiesInContext": entities,
        "l2Hits": totals[8],
        "l2Misses": totals[9],
        "l2Puts": totals[10],
    }


def resources_dto(raw_usage: object) -> dict[str, Any] | None:
    """Build ``RequestResourcesDto`` from a raw ``resources`` payload."""
    if not isinstance(raw_usage, Mapping):
        return None
    usage = cast("Mapping[str, object]", raw_usage)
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


def gc_pauses(
    raw_usage: object, collections: dict[tuple[str, int], dict[str, object]], request_start: int
) -> list[dict[str, Any]]:
    """Build bounded ``RequestGcPauseDto`` items from ``gcPauseRanges`` and GC events."""
    if not isinstance(raw_usage, Mapping):
        return []
    usage = cast("Mapping[str, object]", raw_usage)
    ranges = usage.get("gcPauseRanges")
    if not isinstance(ranges, list | tuple):
        return []
    pauses: list[dict[str, Any]] = []
    for raw_rng in cast("Iterable[object]", ranges):
        if not isinstance(raw_rng, Mapping):
            continue
        rng = cast("Mapping[str, object]", raw_rng)
        collector = str(rng.get("collector") or "")
        after_id = int_or(rng.get("afterId"), 0)
        last_id = int_or(rng.get("lastId"), 0)
        for gc_id in range(after_id + 1, last_id + 1):
            if len(pauses) >= MAX_GC_PAUSES:
                return pauses
            gc_event = collections.get((collector, gc_id))
            if gc_event is None:
                pauses.append(
                    {
                        "collector": collector,
                        "gcId": gc_id,
                        "retained": False,
                        "offsetMillis": None,
                        "pauseMillis": None,
                        "cause": None,
                    }
                )
            else:
                ev_ms = event_epoch_ms(gc_event) or request_start
                pauses.append(
                    {
                        "collector": collector,
                        "gcId": gc_id,
                        "retained": True,
                        "offsetMillis": ev_ms - request_start,
                        "pauseMillis": max(0, int_or(gc_event.get("durationNanos"), 0)) // 1_000_000,
                        "cause": text_or_none(gc_event.get("cause")),
                    }
                )
    return pauses


def _percentile(sorted_values: list[int], p: int) -> int | None:
    if not sorted_values:
        return None
    rank = math.ceil(p / 100.0 * len(sorted_values))
    return sorted_values[min(len(sorted_values) - 1, max(0, rank - 1))]


def route_comparison(
    route: str | None, duration_micros: int, http_events: Iterable[Mapping[str, object]]
) -> dict[str, Any] | None:
    """Build ``RouteComparisonDto`` across retained HTTP events sharing ``route``."""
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
        standing = "ABOVE_P95" if duration_micros > p95 else "ABOVE_P50" if duration_micros > p50 else "AT_OR_BELOW_P50"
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


def _record_touched_db(buckets: dict[str, list[str]], seen: dict[str, set[str]], ev: Mapping[str, object]) -> None:
    src = ev.get("source")
    if src == "sql" and is_sql_executed(ev):
        for tbl in sql_tables(text_or_none(ev.get("sql"))):
            _add_touched(buckets["tables"], seen["tables"], tbl)
        _add_touched(buckets["dataSources"], seen["dataSources"], text_or_none(ev.get("dataSource")))
    elif src == "connection":
        _add_touched(buckets["dataSources"], seen["dataSources"], text_or_none(ev.get("dataSource")))
    elif src == "transaction" and (method := text_or_none(ev.get("method"))):
        suffix = (
            " (begin failed)"
            if not ev.get("begun", True)
            else " (rolled back)"
            if ev.get("rolledBack")
            else " (committed)"
        )
        _add_touched(buckets["transactions"], seen["transactions"], method + suffix)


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
