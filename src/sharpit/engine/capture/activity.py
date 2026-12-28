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
from sharpit.engine.capture.activity_feed import (
    ACTIVITY_LEFT_OUT,
    FeedFilter,
    RowDetails,
    no_request_flag,
    panel_gate,
    render_feed,
)
from sharpit.engine.capture.activity_shape import ENTRY_KEYS as ENTRY_KEYS  # re-exported for the tests
from sharpit.engine.capture.activity_shape import KPI_KEYS as KPI_KEYS
from sharpit.engine.capture.activity_shape import entry as _entry
from sharpit.engine.capture.activity_shape import kpis_from
from sharpit.engine.capture.exchanges import DTO_KEYS as EXCHANGE_KEYS
from sharpit.engine.capture.journal import DURABLE_STATUS_DEFAULTS, RuntimeJournal
from sharpit.engine.capture.request_journal.profiles import NOT_SAMPLED_NOTE
from sharpit.engine.capture.sqltrace import entry_dto, unbroken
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
    "sampling",
)
PROFILE_KEYS = (
    "available", "unavailableReason", "request", "sql", "sqlGroups", "sqlCorrelationApproximate", "exceptions",
    "security", "trace", "timing", "notes", "restCalls", "cacheAccesses", "sections", "correlationTiers",
    "approximate", "childrenSampled",
)  # fmt: skip
EVICTED = "Request is no longer in the buffer"
LEFT_OUT_PROFILE = "Request was not recorded because adaptive sampling left it out"
NO_SOURCE = "Live Activity has no source: request capture is not installed and no other source is available"
APPROXIMATE = (
    "Some statements finished after the response was sent (for example in BackgroundTasks); they are listed here "
    "because they ran under this request's id."
)
BUFFER_SOURCE_FILTERS = (  # JournalActivityReports.JOURNAL_FILTERS_IGNORED
    "The route, run, request id, and no-request filters apply to the feed rendered from the runtime journal "
    "(source=journal); this feed comes from the panel buffers."
)
NO_REQUEST_IGNORED = (  # D-norequest: Spring's 400 body is not in the contract; the value is not echoed
    "The noRequest filter was ignored: its value is not true, false, on, off, yes, no, 1 or 0."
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
CLEAR_CONFIRMATION_REQUIRED = (  # RuntimeJournalService.CONFIRMATION_REQUIRED
    "Clear recording requires confirm=true because it drops every recorded event and aggregate of this run, and the "
    "sharpit agent's evidence recorded with them."
)
JOURNAL_DISABLED = "The runtime journal is disabled (SHARPIT_RUNTIME_JOURNAL_ENABLED=false)."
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
    """None while the runtime journal records and the panel is enabled (D-available), or while at least one buffer
    source is on and available (spec §13.1)."""
    if ctx.capture.journal is not None and panel_gate(ctx.settings)("activity"):
        return None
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
) -> bool:
    if entry["timestamp"] <= since:
        return False
    if wanted_type and entry["type"] != wanted_type:
        return False
    if wanted_severity and entry["severity"] != wanted_severity:
        return False
    return _matches_text(entry, needle)


def _visible(
    entries: list[dict[str, Any]],
    cap: int,
    type: str | None,
    severity: str | None,
    since: int | None,
    q: str | None,
) -> list[dict[str, Any]]:
    wanted_type = (type or "").strip().upper()
    wanted_severity = (severity or "").strip().upper()
    needle = (q or "").strip().lower()
    min_ts = since or 0
    visible: list[dict[str, Any]] = []
    for entry in entries:
        if len(visible) >= cap:
            break
        if _matches_entry(entry, wanted_type, wanted_severity, min_ts, needle):
            visible.append(entry)
    return visible


def _kpis(
    ctx: SharpitContext,
    exchanges: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    statements: list[dict[str, Any]],
    left_out: bool,
) -> dict[str, Any]:
    """As in the journal feed, the statement rate leaves out what only a reserve kept; the slowest one does not.
    Once sampling left a request out, both rates are null, the percentiles and error rate cover the sampled requests
    only, and the error rate is null when none is left."""
    slowest = max(exchanges, key=lambda r: r["durationMs"], default=None)
    sampled = [r for r in exchanges if r.get("childrenSampled") is not False]
    kpis = kpis_from(
        _health(ctx),
        sampled,
        [s["timestamp"] // 1_000_000 for s in unbroken(statements)],
        max((s["durationMillis"] for s in statements), default=None),
        sum(g["status"] == "OPEN" for g in groups),
        slowest,
    )
    if left_out:
        kpis["requestsPerMinute"] = None
        kpis["sqlPerMinute"] = None
        if not sampled:
            kpis["errorRatePercent"] = None
    return kpis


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
    route: str | None = None,
    run: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    no_request: str | bool | None = None,
    window_warning: bool = False,
) -> dict[str, Any]:
    """``LiveActivityController.live``: the feed from the asked source, the journal by default while it records
    (D-source); ``buffers`` ignores the journal-only filters; the journal falls back to the buffers when it does not
    record, with a warning when it was asked for, or when it withholds its events (D-metadata). ``window_warning``:
    a filtered agent read names the journal window (D-warning)."""
    asked = parse_feed_source(source, ctx.masker)
    query = FeedFilter.of(
        type=type, severity=severity, since=since, route=route, run=run, request_id=request_id,
        no_request=no_request, text=q,
    )  # fmt: skip
    notes = [] if no_request_flag(no_request) is not None else [NO_REQUEST_IGNORED]
    if asked != "buffers":
        journal = ctx.capture.journal
        report = None if journal is None else _journal_report(ctx, journal, query, limit, window_warning)
        if report is not None:
            report["warnings"] = [*report["warnings"], *notes]
            return report
        if journal is not None:
            notes.append(METADATA_ONLY_BUFFERS)
        elif asked == "journal":
            notes.append(JOURNAL_UNAVAILABLE)
    if query.journal_only:
        notes.append(BUFFER_SOURCE_FILTERS)
    return _buffer_report(ctx, type, severity, since, limit, q, notes)


def _sampling_status(journal: RuntimeJournal | None) -> dict[str, int | bool] | None:
    """Current adaptive sampling state for the Live Activity feed, or ``None`` when sampling is off."""
    sampler = None if journal is None else journal.sampler
    if sampler is None:
        return None
    return {
        "aboveThreshold": sampler.currently_above_threshold,
        "thresholdPerSecond": sampler.settings.threshold_per_second,
        "sampledRequests": sampler.sampled,
        "unsampledRequests": sampler.unsampled,
    }


def _journal_report(
    ctx: SharpitContext, journal: RuntimeJournal, query: FeedFilter, limit: int | None, window_warning: bool
) -> dict[str, Any] | None:
    """``JournalActivityReports.report`` (``JournalActivityReports.java:89-121``); ``None`` under ``METADATA_ONLY``."""
    found, _ = _sources(ctx)
    exchanges = found["requests"].rows() if "requests" in found else None
    store = found.get("exceptions")
    details = RowDetails.of(exchanges, None if store is None else partial(_group, store))
    feed = render_feed(
        journal, ctx.settings, query, limit, health=_health(ctx), details=details, window_warning=window_warning
    )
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
        "sampling": _sampling_status(journal),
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
    visible = _visible(entries, cap, type, severity, since, q)
    sampling_warning = ctx.capture.left_out(ACTIVITY_LEFT_OUT)
    return {
        "available": bool(found),
        "entries": visible,
        "typeCounts": type_counts,
        "kpis": _kpis(ctx, exchanges, groups, statements, bool(sampling_warning)),
        "sources": list(found),
        "warnings": [*warnings, *sampling_warning, *notes],
        "pageInfo": None,
        "persistenceOption": None,
        "origins": [],
        "sampling": _sampling_status(ctx.capture.journal),
    }


def _unavailable_profile(reason: str, *, children_sampled: bool | None = None) -> dict[str, Any]:
    """``RequestProfileDto.unavailable``."""
    profile: dict[str, Any] = dict.fromkeys(PROFILE_KEYS)
    profile.update(
        available=False, unavailableReason=reason, sql=[], sqlGroups=[], sqlCorrelationApproximate=False,
        exceptions=[], security=[], notes=[], restCalls=[], cacheAccesses=[], sections=[], correlationTiers=[],
        approximate=False, childrenSampled=children_sampled,
    )  # fmt: skip
    return profile


def _children_sampled(row: dict[str, Any]) -> bool | None:
    raw = row.get("childrenSampled")
    return raw if isinstance(raw, bool) else None


def request_profile(ctx: SharpitContext, request_id: str) -> dict[str, Any]:
    """``RequestProfileDto``: what one request did, from the rows that carry its request id."""
    found, _ = _sources(ctx)
    row = found["requests"].get(request_id) if "requests" in found else None
    if row is None:
        journal = ctx.capture.journal
        if "requests" in found and journal is not None and journal.was_unsampled(request_id):
            return _unavailable_profile(LEFT_OUT_PROFILE, children_sampled=False)
        return _unavailable_profile(EVICTED, children_sampled=None)
    request = {k: row[k] for k in EXCHANGE_KEYS}
    if not ctx.settings.panels["http-exchanges"].enabled:  # the headers belong to that panel (spec §7.4)
        request.update(requestHeaders=[], responseHeaders=[])
    statements = [s for s in found["sql"].rows() if s["traceId"] == request_id] if "sql" in found else []
    approximate = any(s["timestamp"] > row["endNs"] for s in statements)
    sql_ms = sum(s["durationMillis"] for s in statements)
    total = row["durationMs"]
    children_sampled = _children_sampled(row)
    sampled = children_sampled is not False
    share = round(10000 * sql_ms / total) / 100 if sampled and total > 0 else None
    notes = [*([] if sampled else [NOT_SAMPLED_NOTE]), *([APPROXIMATE] if approximate else [])]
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
            "sqlPercent": share,
        },
        "notes": notes,
        "restCalls": [],  # no outbound-call or cache capture in sharpit: the 2.2.0 collections stay empty
        "cacheAccesses": [],
        "sections": [],
        "correlationTiers": [],
        "approximate": approximate,
        "childrenSampled": children_sampled,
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


def clear_recording(ctx: SharpitContext, confirmed: bool) -> tuple[int, dict[str, Any]]:
    """``RuntimeJournalService.clear``: the HTTP status and the ``RuntimeJournalClearResult``.

    BootUI's journal tells its listeners to forget what they kept; here the Side Effects rows and the retained HTTP
    exchanges are dropped by name. Counts since startup stay, and ``discard`` moves the loss horizon, so a request
    that lost events to the clear is never judged as complete.
    """
    capture = ctx.capture
    journal = capture.journal
    if journal is None:
        return 404, _clear_result("unavailable", JOURNAL_DISABLED, 0)
    if not confirmed:
        return 400, _clear_result("blocked", CLEAR_CONFIRMATION_REQUIRED, 0)
    cleared: int = journal.status()["retainedEvents"]
    journal.discard()
    if capture.side_effects is not None:
        capture.side_effects.clear_recording()
    if capture.exchanges is not None:
        capture.exchanges.clear()
    noun = "event" if cleared == 1 else "events"
    return 200, _clear_result("cleared", f"Cleared {cleared} recorded {noun} and the aggregates of this run.", cleared)


def _clear_result(status: str, message: str, cleared: int) -> dict[str, Any]:
    return {"status": status, "message": message, "clearedEvents": cleared}


def resources_dto() -> dict[str, Any]:
    """``RuntimeResourcesDto.unavailable``: memory and CPU keys stay null until a sampler fills them (U20)."""
    return {"available": False, "unavailableReason": NO_RESOURCES, "families": [], "points": [], "totals": None}
