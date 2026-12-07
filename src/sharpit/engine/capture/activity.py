"""Live Activity and the request profile (F4, spec §7.4): a read-time merge of F1-F3, no buffer of its own.

Port of BootUI ``LiveActivityAssembler`` (entries, severities, KPIs), ``LiveActivityService`` (filters, limit) and
``RequestProfileAssembler`` with ``SqlTraceGrouping``. Rows are correlated by sharpit's request id (spec §9), not by
BootUI's trace id. Each source is read under its own lock and the DTOs are built outside it.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from functools import partial
from typing import TYPE_CHECKING, Any

from sharpit.engine import sqla
from sharpit.engine.capture.activity_feed import FeedFilter, RowDetails, render_feed
from sharpit.engine.capture.activity_shape import ENTRY_KEYS as ENTRY_KEYS  # re-exported for the tests
from sharpit.engine.capture.activity_shape import KPI_KEYS as KPI_KEYS
from sharpit.engine.capture.activity_shape import entry as _entry
from sharpit.engine.capture.activity_shape import kpis_from
from sharpit.engine.capture.exchanges import DTO_KEYS as EXCHANGE_KEYS
from sharpit.engine.capture.journal import DURABLE_STATUS_DEFAULTS, RuntimeJournal
from sharpit.engine.capture.sqltrace import entry_dto
from sharpit.engine.paging import BadRequest
from sharpit.engine.sqltext import Dialect

if TYPE_CHECKING:
    from sharpit.engine.capture.exceptions import ExceptionStore
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.masking import Masker

REPORT_KEYS = (
    "available",
    "entries",
    "typeCounts",
    "kpis",
    "sources",
    "warnings",
    "pageInfo",
    "persistenceOption",
    "origins",
)
PROFILE_KEYS = (
    "available", "unavailableReason", "request", "sql", "sqlGroups", "sqlCorrelationApproximate", "exceptions",
    "security", "trace", "timing", "notes", "restCalls", "cacheAccesses", "sections", "correlationTiers",
    "approximate",
)  # fmt: skip
EVICTED = "Request is no longer in the buffer"
NO_SOURCE = "Live Activity has no source: request capture is not installed and no other source is available"
APPROXIMATE = (
    "Some statements finished after the response was sent (for example in BackgroundTasks); they are listed here "
    "because they ran under this request's id."
)
BUFFER_SOURCE_FILTERS = (  # JournalActivityReports.JOURNAL_FILTERS_IGNORED
    "The route, run, request id, and no-request filters apply to the feed rendered from the runtime journal "
    "(source=journal); this feed comes from the panel buffers."
)
FEED_SOURCES = ("buffers", "journal")  # ActivityFeedSource
UNKNOWN_SOURCE = "Unknown Live Activity feed source '{}'. Valid sources: buffers, journal."  # ActivityFeedSource.parse
UNKNOWN_SOURCE_WITHHELD = "Unknown Live Activity feed source. Valid sources: buffers, journal."  # D-echo
MAX_ECHO = 64
JOURNAL_UNAVAILABLE = (  # JournalActivityReports.JOURNAL_UNAVAILABLE
    "The runtime journal does not record (SHARPIT_RUNTIME_JOURNAL_ENABLED=false), so this feed comes from the panel "
    "buffers."
)
METADATA_ONLY_BUFFERS = (  # D-metadata
    "The runtime journal withholds its events under metadata-only exposure, so Live Activity is showing the buffers."
)
NO_RESOURCES = "sharpit records no resource track or CPU ledger; the memory figures stay empty until it samples them."
DURABLE_HISTORY_UNAVAILABLE = (
    "Durable Live Activity history is not available; namespace:, application:, and instance: qualifiers apply only "
    "to durable history."
)
MAX_SQL_SUMMARY = 160
MAX_CALL_SITES = 5


def _sources(ctx: SharpitContext) -> tuple[dict[str, Any], list[str]]:
    """Source name -> its buffer, for the sources that are on and available; plus the warnings for the rest."""
    capture = ctx.capture
    found: dict[str, Any] = {}
    warnings: list[str] = []
    exchanges = capture.exchanges
    if exchanges is not None:
        if exchanges.unavailable_reason is None:
            found["requests"] = exchanges
        else:
            warnings.append(f"Requests: {exchanges.unavailable_reason}")
    store = capture.exceptions
    if store is not None and store.unavailable_reason is None:
        found["exceptions"] = store
    recorder = capture.sql_trace  # exists only while the sql-trace panel and SQL tracing are on
    if recorder is not None:
        reason = sqla.unavailable_reason()
        if reason is None:
            found["sql"] = recorder
        else:
            warnings.append(f"SQL: {reason}")
    return found, warnings


def unavailable_reason(ctx: SharpitContext) -> str | None:
    """None while at least one source is on and available (spec §13.1)."""
    found, warnings = _sources(ctx)
    if found:
        return None
    exchanges = ctx.capture.exchanges
    if exchanges is not None and exchanges.unavailable_reason is not None:
        return exchanges.unavailable_reason
    return warnings[0] if warnings else NO_SOURCE


def _summarize_sql(category: str, sql: str) -> str:
    """``LiveActivityAssembler.summarizeSql`` + ``truncate``: the category prefix only when it adds information."""
    text = " ".join(sql.split())
    if category and not text.lower().startswith(category.lower()):
        text = f"{category} {text}" if text else category
    return text if len(text) <= MAX_SQL_SUMMARY else text[:MAX_SQL_SUMMARY] + "…"


def _groups(rows: Iterable[dict[str, Any]], threshold: int) -> list[dict[str, Any]]:
    """Group by the recorder's masked fingerprint; N+1 is a SELECT run ``threshold`` times."""
    by_sql: dict[str, dict[str, Any]] = {}
    for row in rows:
        shape = row["shape"]
        if shape.dialect is Dialect.UNSUPPORTED:  # a hidden statement has no identity: it groups with no other
            continue
        key = shape.fingerprint if shape.fingerprint is not None else shape.text
        group = by_sql.get(key)
        if group is None:
            group = by_sql[key] = {
                "sql": shape.text,
                "category": row["category"] or "OTHER",
                "executions": 0,
                "totalDurationMillis": 0,
                "maxDurationMillis": 0,
                "potentialNPlusOne": False,
                "callSites": [],
            }
        group["executions"] += 1
        group["totalDurationMillis"] += row["durationMillis"]
        group["maxDurationMillis"] = max(group["maxDurationMillis"], row["durationMillis"])
        site = row["callSite"]
        if site is not None and site not in group["callSites"] and len(group["callSites"]) < MAX_CALL_SITES:
            group["callSites"].append(site)
    groups = sorted(by_sql.values(), key=lambda g: -g["executions"])
    for group in groups:
        group["potentialNPlusOne"] = group["category"] == "SELECT" and group["executions"] >= threshold
    return groups


def _request_level(status: int, duration: int, slow_ms: int) -> str:
    if status >= 500:
        return "ERROR"
    if status >= 400:
        return "WARN"
    return "SLOW" if duration >= slow_ms else "OK"


def _sql_level(row: dict[str, Any]) -> str:
    if not row["success"]:
        return "ERROR"
    return "SLOW" if row["slow"] else "OK"


def _request_entries(
    exchanges: list[dict[str, Any]], sql_by_request: dict[str, list[dict[str, Any]]], settings: Any
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    slow_ms = settings.activity_request_slow_threshold_ms
    for r in exchanges:
        status, duration = r["status"], r["durationMs"]
        n_plus_one = any(
            g["potentialNPlusOne"]
            for g in _groups(sql_by_request.get(r["id"], ()), settings.activity_n_plus_one_threshold)
        )
        entries.append(
            _entry(
                id=r["id"],
                type="REQUEST",
                timestamp=r["startNs"] // 1_000_000,
                severity=_request_level(status, duration, slow_ms),
                summary=f"{r['method']} {r['path']}",
                detail=f"{status} · {duration}ms",
                durationMs=duration,
                correlationId=r["id"],
                method=r["method"],
                path=r["path"],
                status=status,
                profileable=True,
                securedPrincipal=r["principal"],
                sqlNPlusOneSuspected=n_plus_one,
            )
        )
    return entries


def _sql_entries(statements: list[dict[str, Any]], request_ids: set[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for s in statements:
        rid = s["traceId"]
        entries.append(
            _entry(
                id=f"sql-{s['id']}",
                type="SQL",
                timestamp=s["timestamp"] // 1_000_000,
                severity=_sql_level(s),
                summary=_summarize_sql(s["category"], s["sql"]),
                detail=None if s["success"] else s["errorMessage"],
                durationMs=s["durationMillis"],
                correlationId=rid,
                thread=s["thread"],
                parentId=rid if rid in request_ids else None,
            )
        )
    return entries


def _exception_entries(groups: list[dict[str, Any]], request_ids: set[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for g in groups:
        rid = g["lastTraceId"]
        detail = g["location"]
        if g["count"] > 1:
            detail = f"{detail or ''} ×{g['count']}".strip()
        entries.append(
            _entry(
                id=f"exc-{g['id']}",
                type="EXCEPTION",
                exceptionGroupId=g["id"],
                timestamp=g["lastSeen"],
                severity="ERROR",
                summary=g["exceptionClassName"] + (f": {g['message']}" if g["message"] is not None else ""),
                detail=detail,
                correlationId=rid,
                method=g["lastRequestMethod"],
                path=g["lastRequestPath"],
                thread=g["lastThread"],
                parentId=rid if rid in request_ids else None,
            )
        )
    return entries


def _requests_on_route(exchanges: list[dict[str, Any]], route: str | None) -> set[str] | None:
    """``JournalActivityFeed.requestsOnRoute``: match either ``METHOD /template`` or ``/template``."""
    wanted = (route or "").strip()
    if not wanted:
        return None
    return {
        r["id"]
        for r in exchanges
        if wanted in (f"{(r['method'] or 'UNKNOWN').strip().upper()} {r['route']}", r["route"])
    }


def _matches_text(entry: dict[str, Any], needle: str) -> bool:
    return not needle or any(
        needle in str(entry[k]).lower() for k in ("summary", "detail", "path", "method", "correlationId") if entry[k]
    )


def _matches_entry(
    entry: dict[str, Any],
    wanted_type: str,
    wanted_severity: str,
    since: int,
    needle: str,
    route_requests: set[str] | None,
) -> bool:
    if entry["timestamp"] <= since:
        return False
    if wanted_type and entry["type"] != wanted_type:
        return False
    if wanted_severity and entry["severity"] != wanted_severity:
        return False
    if route_requests is not None:
        owner = entry["id"] if entry["type"] == "REQUEST" else entry["parentId"]
        if owner is None or owner not in route_requests:
            return False
    return _matches_text(entry, needle)


def _visible(
    entries: list[dict[str, Any]],
    cap: int,
    type: str | None,
    severity: str | None,
    since: int | None,
    q: str | None,
    route_requests: set[str] | None = None,
) -> list[dict[str, Any]]:
    wanted_type = (type or "").strip().upper()
    wanted_severity = (severity or "").strip().upper()
    needle = (q or "").strip().lower()
    min_ts = since or 0
    visible: list[dict[str, Any]] = []
    for entry in entries:
        if len(visible) >= cap:
            break
        if _matches_entry(entry, wanted_type, wanted_severity, min_ts, needle, route_requests):
            visible.append(entry)
    return visible


def _kpis(
    ctx: SharpitContext,
    exchanges: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    statements: list[dict[str, Any]],
) -> dict[str, Any]:
    return kpis_from(
        _health(ctx),
        exchanges,
        [s["timestamp"] // 1_000_000 for s in statements],
        max((s["durationMillis"] for s in statements), default=None),
        sum(g["status"] == "OPEN" for g in groups),
    )


def _health(ctx: SharpitContext) -> str | None:
    return getattr(ctx.peek("health"), "last_status", None)  # cached only: never runs a check


def _printable(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cc")


def parse_feed_source(value: str | None, masker: Masker) -> str | None:
    """``ActivityFeedSource.parse``: ``buffers`` or ``journal``, ignoring case; ``None`` for a blank value (the
    default). Any other value is a ``BadRequest`` echoing it masked, stripped of control characters and cut at 64
    characters (D-echo), or without it when masking withholds it."""
    if value is None or not value.strip():
        return None
    name = value.strip()
    if name.lower() in FEED_SOURCES:
        return name.lower()
    masked = masker.mask_text(name)
    shown = None if masked is None else masker.mask_text(_printable(masked))  # stripping can join a secret keyword
    if shown is None:
        raise BadRequest(UNKNOWN_SOURCE_WITHHELD)
    raise BadRequest(UNKNOWN_SOURCE.format(shown[:MAX_ECHO]))


def activity_report(
    ctx: SharpitContext,
    type: str | None,
    severity: str | None,
    since: int | None,
    limit: int | None,
    q: str | None,
    *,
    journal_filters: bool = False,
    route: str | None = None,
    run: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    no_request: str | bool | None = None,
) -> dict[str, Any]:
    """``LiveActivityController.live``: the feed from the asked source. The default serves the buffers until it flips
    to the journal (Task 22); ``buffers`` ignores the journal-only filters; ``journal`` falls back to the buffers with
    a warning when the journal does not record or withholds its events (D-metadata)."""
    asked = parse_feed_source(source, ctx.masker)
    if asked is None:  # get_live_activity's route and run apply to the buffers until the default flips
        if journal_filters:
            return _buffer_report(ctx, type, severity, since, limit, q, [BUFFER_SOURCE_FILTERS])
        return _buffer_report(ctx, type, severity, since, limit, q, [], route=route, run=run)
    query = FeedFilter.of(
        type=type, severity=severity, since=since, route=route, run=run, request_id=request_id,
        no_request=no_request, text=q,
    )  # fmt: skip
    notes: list[str] = []
    if asked == "journal":
        journal = ctx.capture.journal
        report = None if journal is None else _journal_report(ctx, journal, query, limit)
        if report is not None:
            return report
        notes.append(JOURNAL_UNAVAILABLE if journal is None else METADATA_ONLY_BUFFERS)
    if journal_filters or query.journal_only:
        notes.append(BUFFER_SOURCE_FILTERS)
    return _buffer_report(ctx, type, severity, since, limit, q, notes)


def _journal_report(
    ctx: SharpitContext, journal: RuntimeJournal, query: FeedFilter, limit: int | None
) -> dict[str, Any] | None:
    """``JournalActivityReports.report`` (``JournalActivityReports.java:89-121``); ``None`` under ``METADATA_ONLY``."""
    found, _ = _sources(ctx)
    exchanges = found["requests"].rows() if "requests" in found else None
    store = found.get("exceptions")
    details = RowDetails.of(exchanges, None if store is None else partial(_group, store))
    feed = render_feed(journal, ctx.settings, query, limit, health=_health(ctx), details=details)
    if feed is None:
        return None
    return {
        "available": True,
        "entries": feed.entries,
        "typeCounts": feed.type_counts,
        "kpis": feed.kpis,
        "sources": feed.sources,
        "warnings": feed.warnings,
        "pageInfo": None,
        "persistenceOption": None,
        "origins": [],
    }


def _group(store: ExceptionStore, group_id: str) -> dict[str, Any] | None:
    """The exception store's masked group, for the row details (D-details)."""
    detail = store.detail(group_id)
    return None if detail is None else detail["group"]


def _buffer_report(
    ctx: SharpitContext,
    type: str | None,
    severity: str | None,
    since: int | None,
    limit: int | None,
    q: str | None,
    notes: list[str],
    *,
    route: str | None = None,
    run: str | None = None,
) -> dict[str, Any]:
    """``LiveActivityReport`` from the panel buffers, newest first; ``typeCounts`` and KPIs count every entry, before
    the filters; ``notes`` follow the buffers' own warnings."""
    settings = ctx.settings
    found, warnings = _sources(ctx)
    exchanges: list[dict[str, Any]] = found["requests"].rows() if "requests" in found else []
    groups: list[dict[str, Any]] = found["exceptions"].report()["groups"] if "exceptions" in found else []
    statements: list[dict[str, Any]] = found["sql"].rows() if "sql" in found else []
    request_ids = {r["id"] for r in exchanges}
    sql_by_request: dict[str, list[dict[str, Any]]] = {}
    for row in statements:
        if row["traceId"] is not None:
            sql_by_request.setdefault(row["traceId"], []).append(row)

    entries = [
        *_request_entries(exchanges, sql_by_request, settings),
        *_sql_entries(statements, request_ids),
        *_exception_entries(groups, request_ids),
    ]
    entries.sort(key=lambda e: e["timestamp"], reverse=True)
    type_counts: dict[str, int] = {}
    for entry in entries:
        type_counts[entry["type"]] = type_counts.get(entry["type"], 0) + 1

    cap = settings.activity_max_entries if not limit or limit <= 0 else min(limit, settings.activity_max_entries)
    wanted_run = (run or "").strip()
    if wanted_run and wanted_run != ctx.run_id:
        visible = []
    else:
        route_requests = _requests_on_route(exchanges, route)
        visible = _visible(entries, cap, type, severity, since, q, route_requests)
    return {
        "available": bool(found),
        "entries": visible,
        "typeCounts": type_counts,
        "kpis": _kpis(ctx, exchanges, groups, statements),
        "sources": list(found),
        "warnings": [*warnings, *notes],
        "pageInfo": None,
        "persistenceOption": None,
        "origins": [],
    }


def _unavailable_profile(reason: str) -> dict[str, Any]:
    """``RequestProfileDto.unavailable``."""
    profile: dict[str, Any] = dict.fromkeys(PROFILE_KEYS)
    profile.update(
        available=False, unavailableReason=reason, sql=[], sqlGroups=[], sqlCorrelationApproximate=False,
        exceptions=[], security=[], notes=[], restCalls=[], cacheAccesses=[], sections=[], correlationTiers=[],
        approximate=False,
    )  # fmt: skip
    return profile


def request_profile(ctx: SharpitContext, request_id: str) -> dict[str, Any]:
    """``RequestProfileDto``: what one request did, from the rows that carry its request id."""
    found, _ = _sources(ctx)
    row = found["requests"].get(request_id) if "requests" in found else None
    if row is None:
        return _unavailable_profile(EVICTED)
    request = {k: row[k] for k in EXCHANGE_KEYS}
    if not ctx.settings.panels["http-exchanges"].enabled:  # the headers belong to that panel (spec §7.4)
        request.update(requestHeaders=[], responseHeaders=[])
    statements = [s for s in found["sql"].rows() if s["traceId"] == request_id] if "sql" in found else []
    approximate = any(s["timestamp"] > row["endNs"] for s in statements)
    sql_ms = sum(s["durationMillis"] for s in statements)
    total = row["durationMs"]
    return {
        "available": True,
        "unavailableReason": None,
        "request": request,
        "sql": [entry_dto(s) for s in statements],
        "sqlGroups": _groups(statements, ctx.settings.activity_n_plus_one_threshold),
        "sqlCorrelationApproximate": approximate,
        "exceptions": found["exceptions"].request_occurrences(request_id) if "exceptions" in found else [],
        "security": [],
        "trace": None,
        "timing": {
            "totalMs": total,
            "sqlMs": sql_ms,
            "sqlCount": len(statements),
            "sqlPercent": round(10000 * sql_ms / total) / 100 if total > 0 else None,
        },
        "notes": [APPROXIMATE] if approximate else [],
        "restCalls": [],  # no outbound-call or cache capture in sharpit: the 2.2.0 collections stay empty
        "cacheAccesses": [],
        "sections": [],
        "correlationTiers": [],
        "approximate": approximate,
    }


def journal_status_dto(journal: RuntimeJournal | None = None) -> dict[str, Any]:
    """``RuntimeJournalStatusDto`` from the retained journal, or its disabled status when it is off."""
    if journal is not None:
        return journal.status()
    return {
        "enabled": False,
        "runId": None,
        "retainedEvents": 0,
        "retainedBytes": 0,
        "maxEvents": 0,
        "maxBytes": 0,
        "reservedEvents": 0,
        "reservedCapacity": 0,
        "evictedEvents": 0,
        "bindingBound": None,
        "oldestRetainedAt": None,
        "queueDepth": 0,
        "queueCapacity": 0,
        "recorded": {},
        "dropped": {},
        "droppedEvents": 0,
        "previousRuns": [],
        "previousRunsUnavailable": None,
        "agentEvidence": None,
        **DURABLE_STATUS_DEFAULTS,
    }


def resources_dto() -> dict[str, Any]:
    """``RuntimeResourcesDto.unavailable``: memory and CPU keys stay null until a sampler fills them (U20)."""
    return {"available": False, "unavailableReason": NO_RESOURCES, "families": [], "points": [], "totals": None}
