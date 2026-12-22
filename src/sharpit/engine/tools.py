"""Tool catalogue and dispatcher shared by the MCP server and the CLI endpoints.

Port of BootUI ``McpToolCatalog`` (the seven MVP rows), ``McpToolSchema`` rendered as in ``BootUiMcpService.schema``,
``McpToolDescriptions``, ``McpArguments.normalize``, ``McpDispatcher.callTool``, ``CliService`` and ``CliOutcomes``.
MCP exposes only BootUI's ``pentest_scan`` action; other actions remain CLI-only. Each ``via``
has its own caps, slots and counters, as BootUI's MCP and CLI each own a dispatcher.

Timeout: Python threads cannot be interrupted (BootUI cancels the future), so the call's slot is released exactly
once, by whichever comes first of the worker finishing or the caller giving up; an abandoned worker runs on.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from sharpit.engine import appsource, sqla
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.retention import AdvisorViolationError
from sharpit.engine.capture import activity
from sharpit.engine.capture.activity_query import ActivityFilter
from sharpit.engine.capture.exceptions import unknown_group
from sharpit.engine.capture.exchanges import unavailable_report
from sharpit.engine.capture.routes import NOT_INSTALLED, summarize_http_routes
from sharpit.engine.capture.sqltrace import SqlTraceRecorder
from sharpit.engine.capture.sqltrace import unavailable_report as sql_trace_unavailable
from sharpit.engine.collectors.alembic import alembic_report
from sharpit.engine.collectors.beans import beans_report
from sharpit.engine.collectors.config import config_report
from sharpit.engine.collectors.health import health_service
from sharpit.engine.collectors.loggers import loggers_report
from sharpit.engine.collectors.mappings import mappings_flat
from sharpit.engine.collectors.overview import overview_dto
from sharpit.engine.collectors.pools import pools_report
from sharpit.engine.collectors.restapi.service import RestApiService
from sharpit.engine.collectors.threads import threads_report
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.inventory import inventory
from sharpit.engine.collectors.vulns.service import VulnerabilityService, select_provider
from sharpit.engine.context import SharpitContext
from sharpit.engine.endpoints import endpoint_targets
from sharpit.engine.lowfootprint import LowFootprintService
from sharpit.engine.paging import paged
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.sources import sqlite
from sharpit.engine.spi import ApiModel, HostLoopProvider
from sharpit.engine.sqla import sql_trace_unavailable_reason

Via = Literal["mcp", "cli"]

# JSON-RPC codes (McpProtocol)
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_DISABLED = -32000
SERVER_AT_CAPACITY = -32001
TOOL_TIMEOUT = -32002
RESPONSE_TOO_LARGE = -32003
INTERNAL_ERROR_MESSAGE = "Internal error"
UNKNOWN_TOOL_PREFIX = "Unknown tool: "
UNAVAILABLE_TOOL_PREFIX = "Tool not available in this application: "  # McpProtocol.UNAVAILABLE_TOOL_PREFIX

SERVER_NAME = "sharpit"
CLI_DISABLED_MESSAGE = "sharpit CLI endpoint is disabled. Set SHARPIT_CLI_ENABLED=true to allow command-line access."


class RpcError(Exception):
    """A JSON-RPC protocol error (``McpDispatchOutcome.ProtocolError``)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ToolCallError(Exception):
    """An in-band refusal (MCP ``isError:true``); ``status`` is the HTTP status the CLI answers with."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


RESUME_HINT = (
    "Recording is held by low-footprint mode, not a quiet application. "
    "Call disable_low_footprint (sharpit low-footprint disable) to resume; cleared data is gone. "
    "Native statistics and Java-agent instrumentation may still run."
)


def low_footprint_resume_error(tool_name: str) -> ToolCallError:
    return ToolCallError(f"Cannot run {tool_name}. {RESUME_HINT}", 409)


@dataclass(frozen=True)
class CallContext:
    ctx: SharpitContext
    scope: Mapping[str, object]  # the HTTP request scope: get_overview reads serverPort/contextPath from it
    host_loop_provider: HostLoopProvider | None = None

    def __post_init__(self) -> None:
        if self.host_loop_provider is None:
            # Preserve direct engine callers by binding their loop once, at invocation construction.
            object.__setattr__(self, "host_loop_provider", BoundHostLoopProvider(self.ctx.capture.loop))


@dataclass(frozen=True)
class BoundHostLoopProvider:
    loop: asyncio.AbstractEventLoop | None

    def current_loop(self) -> asyncio.AbstractEventLoop | None:
        return self.loop


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    panel: str
    action: bool
    handler: Callable[[CallContext, dict[str, Any]], dict[str, Any]]
    default_limit: int | None = None  # an absent ``limit`` (None: the via's max results); still capped by it

    @property
    def on_mcp(self) -> bool:
        """Read tools and BootUI's one MCP action tool; every other action stays CLI-only."""
        return not self.action or self.name == "pentest_scan"


# --- Schemas (BootUiMcpService.schema) ------------------------------------------------------------------------------

_LIMIT: dict[str, Any] = {
    "type": "integer",
    "minimum": 1,
    "description": "Optional maximum number of items to return. Capped by the SHARPIT_MCP_MAX_RESULTS server limit.",
}
_NONE: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
_QUERY_LIMIT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Optional case-insensitive filter applied to the results."},
        "limit": _LIMIT,
    },
    "additionalProperties": False,
}
_OFFSET: dict[str, Any] = {"type": "integer", "minimum": 0, "default": 0}
_QUERY_LIMIT_OFFSET: dict[str, Any] = {**_QUERY_LIMIT, "properties": {**_QUERY_LIMIT["properties"], "offset": _OFFSET}}
_VULNERABILITIES_QUERY_LIMIT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": (
                "Optional case-insensitive filter for package names, versions, advisory IDs, aliases, licence values, "
                "SPDX identifiers, and licence categories."
            ),
        },
        "limit": _LIMIT,
    },
    "additionalProperties": False,
}
_QUERY: dict[str, Any] = {
    "type": "object",
    "properties": {"query": _QUERY_LIMIT["properties"]["query"]},
    "additionalProperties": False,
}
_LIMIT_ONLY: dict[str, Any] = {"type": "object", "properties": {"limit": _LIMIT}, "additionalProperties": False}
_ID: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "description": "Exact identifier of the resource to fetch."}},
    "required": ["id"],
    "additionalProperties": False,
}
_RULE_VIOLATIONS: dict[str, Any] = {  # BootUiMcpService.schema RULE_VIOLATIONS
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Exact identifier of the resource to fetch.", "minLength": 1},
        "scanId": {
            "type": "string",
            "minLength": 1,
            "description": "The cached report's violationDetails.scanId. Never starts a scan.",
        },
        "offset": _OFFSET,
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "Page size, default 100, capped at min(1000, SHARPIT_MCP_MAX_RESULTS).",
            "default": 100,
        },
    },
    "required": ["id", "scanId"],
    "additionalProperties": False,
}
_SCHEMA_NAMES = {
    (): "NONE",
    ("limit",): "LIMIT",
    ("query",): "QUERY",
    ("query", "limit"): "QUERY_LIMIT",
    ("query", "limit", "offset"): "QUERY_LIMIT_OFFSET",
    ("id",): "ID",
    ("id", "scanId", "offset", "limit"): "RULE_VIOLATIONS",
}


_ADVISOR_GUIDANCE = (  # McpToolDescriptions.advisorGuidance
    " sampleViolations are bounded previews (up to 10), not the full violationCount. Use violationDetails.scanId "
    "with get_rest_api_rule_violations to page cached retained details without scanning again. Check truncated for "
    "missing details, including retention overflow; a terminal page does not guarantee completeness when truncated. "
    "Verify each finding before changing code."
)


# --- Handlers (BootUiMcpTools) --------------------------------------------------------------------------------------


def vulnerability_service(ctx: SharpitContext) -> VulnerabilityService:
    """The per-install service, shared by the REST routes and the tools (seeded in tests under the same key)."""
    settings = ctx.settings
    epss_uri = settings.vulnerabilities_epss_base_uri
    return ctx.lazy(
        "vulnerabilities",
        lambda: VulnerabilityService(
            settings,
            select_provider(settings, ctx.masker),
            None if epss_uri is None else EpssClient(epss_uri, settings.vulnerabilities_request_timeout),
            inventory,
            dismissal_store(ctx),
            ctx.single_flight,
        ),
    )


def dismissal_store(ctx: SharpitContext) -> DismissalStore:
    """The one per-install store every advisor and the dismissed-rules routes share."""
    return ctx.lazy("dismissals", lambda: DismissalStore.for_settings(ctx.settings))


_NO_ROUTE_MODEL = ApiModel((), (), ("This framework adapter does not expose route details.",), exposure_available=False)


def rest_api_source_index(ctx: SharpitContext) -> appsource.SourceIndex | None:
    """The host's source index the error-contract panel and the REST API rules both read; None: no app root found."""
    app = getattr(ctx.introspector, "app", None)
    reasons: list[str] = []
    root = appsource.resolve_app_root(
        app,
        sys.modules,
        app_package=ctx.settings.app_package,
        reasons=reasons,
        endpoints=endpoint_targets(ctx.introspector),
    )
    if root is None:
        return None
    index = appsource.build_index(root)
    if reasons:
        index.limitations[:0] = reasons
    return index


def pentesting_source_index(ctx: SharpitContext) -> appsource.SourceIndex | None:
    """Build the host's source index only when the explicit Pentesting scan requests it."""
    index = rest_api_source_index(ctx)
    if index is not None and not index.modules and not index.limitations:
        index.limitations.append("no Python source files were read")  # e.g. a package shipped as .pyc only
    return index


_REST_API_NAMING_WARNING_PREFIXES = (
    "Ignoring invalid SHARPIT_REST_API_NAMING_EXTRA_ACTION_WORDS value",
    "Ignoring invalid SHARPIT_REST_API_NAMING_IGNORED_WORDS value",
)


def rest_api_service(ctx: SharpitContext) -> RestApiService:
    """The per-install REST API advisor (seeded in tests under the same key); scans hold their own single-flight."""
    source: Any = getattr(ctx.introspector, "api_model", None)  # duck-typed: not part of the AppIntrospector SPI
    model = cast("Callable[[], ApiModel]", source) if callable(source) else (lambda: _NO_ROUTE_MODEL)
    naming_warnings = tuple(
        warning for warning in ctx.settings.warnings if warning.startswith(_REST_API_NAMING_WARNING_PREFIXES)
    )
    return ctx.lazy(
        "rest-api",
        lambda: RestApiService(
            model,
            dismissal_store(ctx),
            ctx.masker,
            ctx.lazy("singleflight:rest-api-scan", SingleFlight),
            max_retained=ctx.settings.advisors_max_retained_violations,
            index=lambda: rest_api_source_index(ctx),
            extra_action_words=ctx.settings.rest_api_naming_extra_action_words,
            ignored_words=ctx.settings.rest_api_naming_ignored_words,
            naming_configuration_warnings=naming_warnings,
        ),
    )


def _rest_api_violations(call: CallContext, args: dict[str, Any]) -> dict[str, Any]:
    service = rest_api_service(call.ctx)
    try:
        return service.violations(args["id"], args["scanId"], args["offset"], args["pageLimit"], args["maxResults"])
    except AdvisorViolationError as exc:  # BootUI: the advisor's status and message, in band
        raise ToolCallError(exc.message, exc.status) from None


def exceptions_report(ctx: SharpitContext) -> dict[str, Any]:
    """``ExceptionsReport``; empty and unavailable when exception capture is not installed for this context."""
    store = ctx.capture.exceptions
    if store is None:
        return {
            "available": False,
            "unavailableReason": "Exception capture is not installed",
            "maxGroups": ctx.settings.exceptions_max_groups,
            "totalExceptions": 0,
            "groups": [],
            "caughtInCode": None,
        }
    return store.report()


def exception_detail(ctx: SharpitContext, gid: str) -> dict[str, Any]:
    store = ctx.capture.exceptions
    detail = store.detail(gid) if store is not None else None
    if detail is None:
        raise ToolCallError(unknown_group(gid), 404)
    return detail


def clear_exceptions(ctx: SharpitContext) -> dict[str, Any]:
    if ctx.capture.exceptions is not None:
        ctx.capture.exceptions.clear()
    return {"cleared": True}


def sql_trace_report(ctx: SharpitContext) -> dict[str, Any]:
    """``SqlTraceReport``; unavailable while tracing is off or SQLAlchemy is not imported."""
    recorder = ctx.capture.sql_trace
    reason = sql_trace_unavailable_reason(ctx)
    if recorder is None or reason is not None:
        return sql_trace_unavailable(reason or sqla.TRACING_DISABLED)
    registry = ctx.capture.engine_registry
    sources = registry.names() if registry is not None else []
    traced = sqla.sqlite3_traced(ctx)
    if traced:
        sources = [*sources, "sqlite3"]
    report = recorder.report(sources)
    report["warnings"] = [*report["warnings"], *(sqlite.limitations() if traced else [])]
    return report


def _sql_trace_action(ctx: SharpitContext, action: Callable[[SqlTraceRecorder], None]) -> dict[str, Any]:
    if ctx.capture.sql_trace is not None:
        action(ctx.capture.sql_trace)
    return sql_trace_report(ctx)


def _resume_sql_trace(ctx: SharpitContext) -> dict[str, Any]:
    service = ctx.peek("low-footprint")
    if isinstance(service, LowFootprintService) and service.enabled:
        raise low_footprint_resume_error("resume_sql_trace_recording")
    return _sql_trace_action(ctx, lambda recorder: recorder.set_recording(True))


def http_exchanges_report(
    ctx: SharpitContext,
    q: str | None,
    method: str | None,
    status_class: str | None,
    offset: int | None,
    limit: int | None,
    route: str | None = None,
) -> dict[str, Any]:
    """``HttpExchangesReport``; unavailable when request capture is not installed for this context."""
    buffer = ctx.capture.exchanges
    if buffer is None:
        return unavailable_report(NOT_INSTALLED)
    return buffer.report(q, method, status_class, offset, limit, route)


def _sql_traces_view(ctx: SharpitContext, query: str | None, limit: int) -> dict[str, Any]:
    """``McpAgentViews.sqlTraces``: the report with its entries filtered by ``query`` and capped, plus ``page``."""
    report = sql_trace_report(ctx)
    entries, page = paged(report["entries"], query, None, limit, lambda e: (e["sql"], e["errorMessage"], e["callSite"]))
    return {**report, "entries": entries, "page": page}


def _log_tail_view(ctx: SharpitContext, query: str | None, limit: int) -> dict[str, Any]:
    """``McpAgentViews.logTail``: the newest ``limit`` matching lines, oldest first, plus ``page``."""
    newest = log_tail_lines(ctx)[::-1]
    lines, page = paged(newest, query, None, limit, lambda line: (line["message"], line["logger"], line["level"]))
    return {"entries": lines[::-1], "page": page}


VULNERABILITIES_DEFAULT_LIMIT: Final[int] = 10  # McpAgentViews constants
ADVISORIES_PER_DEPENDENCY: Final[int] = 5
ADVISORY_LIST_ITEMS: Final[int] = 3
CANDIDATE_PREVIEW_ITEMS: Final[int] = 2
INVENTORY_DEFAULT_LIMIT: Final[int] = 25
_EMPTY_ASSESSMENT: Mapping[str, Any] = {}


def _unassessed_count(dep: dict[str, Any]) -> int:
    return int(_assessment(dep).get("unassessedAdvisoryCount", 0))


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value``, which the caller has already checked is a mapping, as a typed one."""
    return cast("Mapping[str, Any]", value)


def _assessment(dep: dict[str, Any]) -> Mapping[str, Any]:
    raw = dep.get("assessment")
    return _mapping(raw) if isinstance(raw, Mapping) else _EMPTY_ASSESSMENT


def _vulnerability_sort_key(dep: dict[str, Any]) -> int:
    if dep["vulnerabilityCount"] > 0:
        return 0
    return 1 if _unassessed_count(dep) > 0 else 2


def _compact_candidates(
    ids: list[str],
    count: int,
    needle: str,
    mask: Callable[[str | None], str | None],
) -> tuple[list[str], int, int]:
    ranked = sorted(ids, key=lambda cid: not (bool(needle) and needle in cid.lower()))
    kept = [m for cid in ranked[:CANDIDATE_PREVIEW_ITEMS] if (m := mask(cid)) is not None]
    return kept, len(kept), max(0, count - len(kept))


def _advisories_summary(
    listed: int,
    omitted: int,
    details_omitted: int,
    unassessed_candidates: int,
    candidate_ids_listed: int,
    candidate_ids_omitted: int,
) -> dict[str, Any]:
    hint = (
        None
        if omitted == 0 and details_omitted == 0 and unassessed_candidates == 0
        else (
            f"Each listed dependency keeps at most {ADVISORIES_PER_DEPENDENCY} advisories with masked details "
            f"(detailsOmitted is 0) and at most {ADVISORY_LIST_ITEMS} aliases, references, and fixedVersions; "
            "listed and omitted include dismissed advisories. Without query, clean dependencies are omitted; "
            "a query matches packageName, version, advisory IDs, aliases, and unassessedAdvisoryIds "
            "(case-insensitive substring) across all dependencies without lifting the "
            f"{ADVISORIES_PER_DEPENDENCY}-advisory cap. unassessedCandidates counts candidate associations across "
            "the full report before filtering or paging, not findings. candidateIdsListed and "
            "candidateIdsOmitted describe the listed dependencies; each keeps at most "
            f"{CANDIDATE_PREVIEW_ITEMS} candidate IDs, query matches first (dropped under METADATA_ONLY exposure). "
            "Query a candidate ID to bring it into the preview."
        )
    )
    return {
        "listed": listed,
        "omitted": omitted,
        "detailsOmitted": details_omitted,
        "perDependency": ADVISORIES_PER_DEPENDENCY,
        "unassessedCandidates": unassessed_candidates,
        "candidateIdsListed": candidate_ids_listed,
        "candidateIdsOmitted": candidate_ids_omitted,
        "hint": hint,
    }


def _vulnerabilities_view(ctx: SharpitContext, query: str | None, limit: int) -> dict[str, Any]:
    """``McpAgentViews.vulnerabilities``: dependencies with findings or unassessed candidates (any dependency
    under a ``query``), capped, each with at most 5 advisories and 3 items per advisory list, plus ``advisories``
    and ``page``. Free text is masked; the cached report is never mutated."""
    report = vulnerability_service(ctx).report()
    raw_deps: list[dict[str, Any]] = report["dependencies"]
    needle = (query or "").strip().lower()
    deps = raw_deps if needle else [d for d in raw_deps if d["vulnerabilityCount"] > 0 or _unassessed_count(d) > 0]
    ordered = sorted(deps, key=_vulnerability_sort_key)
    page_deps, page = paged(ordered, query, None, limit, _dependency_text)
    mask = ctx.masker.mask_text
    compacted: list[dict[str, Any]] = []
    listed = omitted = candidate_listed = candidate_omitted = 0
    for dep in page_deps:
        item, dep_listed, dep_omitted, dep_c_listed, dep_c_omitted = _compact_dependency(dep, mask, needle)
        compacted.append(item)
        listed += dep_listed
        omitted += dep_omitted
        candidate_listed += dep_c_listed
        candidate_omitted += dep_c_omitted
    unassessed_total = sum(_unassessed_count(d) for d in raw_deps)
    advisories = _advisories_summary(listed, omitted, 0, unassessed_total, candidate_listed, candidate_omitted)
    return {
        **report,
        "scan": {**report["scan"], "message": mask(report["scan"]["message"])},
        "dependencies": compacted,
        "advisories": advisories,
        "page": page,
    }


def _dependency_text(dep: dict[str, Any]) -> list[str | None]:
    vulns = dep["vulnerabilities"]
    aliases = (a for v in vulns for a in v["aliases"])
    assessment = _assessment(dep)
    unassessed = cast("Sequence[str]", assessment.get("unassessedAdvisoryIds") or ())
    return [
        dep["packageName"],
        dep.get("version"),
        *(v["id"] for v in vulns),
        *aliases,
        *unassessed,
        *_license_terms(dep),
    ]


def _license_terms(dep: Mapping[str, Any]) -> list[str | None]:
    evidence = dep.get("license")
    if not isinstance(evidence, Mapping):
        return []
    license_evidence = _mapping(evidence)
    entries = license_evidence.get("entries", ())
    if not isinstance(entries, Sequence):
        return []
    terms: list[str | None] = []
    for raw_entry in cast("Sequence[Any]", entries):
        if not isinstance(raw_entry, Mapping):
            continue
        entry = _mapping(raw_entry)
        terms.extend((entry.get("value"), entry.get("spdxId")))
        category = entry.get("category")
        if isinstance(category, str):
            terms.extend((category, category.replace("_", " ")))
    return terms


def _compact_dependency(
    dep: dict[str, Any], mask: Callable[[str | None], str | None], needle: str
) -> tuple[dict[str, Any], int, int, int, int]:
    vulns = dep["vulnerabilities"]
    kept = vulns[:ADVISORIES_PER_DEPENDENCY]
    advisories = [
        {
            **v,
            "summary": mask(v["summary"]),
            "details": mask(v["details"]),
            **{key: v[key][:ADVISORY_LIST_ITEMS] for key in ("aliases", "references", "fixedVersions")},
        }
        for v in kept
    ]
    summary = {"total": len(vulns), "returned": len(kept), "truncated": len(kept) < len(vulns)}
    result: dict[str, Any] = {**dep, "vulnerabilities": advisories, "advisories": summary}
    evidence = dep.get("license")
    if isinstance(evidence, Mapping):
        result["license"] = _compact_license(_mapping(evidence), needle)
    assessment = _assessment(dep)
    c_listed = c_omitted = 0
    if assessment is not _EMPTY_ASSESSMENT:
        ids = [str(item) for item in cast("Iterable[Any]", assessment.get("unassessedAdvisoryIds") or ())]
        count = int(assessment.get("unassessedAdvisoryCount", 0))
        kept_ids, c_listed, c_omitted = _compact_candidates(ids, count, needle, mask)
        result["assessment"] = {**assessment, "unassessedAdvisoryIds": kept_ids}
    return result, len(kept), len(vulns) - len(kept), c_listed, c_omitted


def _license_matches(entry: Mapping[str, Any], needle: str) -> bool:
    category = entry.get("category")
    return any(
        isinstance(value, str) and needle in value.lower()
        for value in (
            entry.get("value"),
            entry.get("spdxId"),
            category,
            category.replace("_", " ") if isinstance(category, str) else None,
        )
    )


def _compact_license(evidence: Mapping[str, Any], needle: str) -> dict[str, Any]:
    raw_entries = evidence.get("entries", ())
    entries: list[Mapping[str, Any]] = []
    if isinstance(raw_entries, Sequence) and not isinstance(raw_entries, (str, bytes)):
        entries.extend(
            _mapping(raw_entry) for raw_entry in cast("Sequence[Any]", raw_entries) if isinstance(raw_entry, Mapping)
        )
    matching = sorted(entries, key=lambda entry: not (bool(needle) and _license_matches(entry, needle)))
    incomplete = bool(evidence.get("incomplete")) or len(matching) > 1
    compacted: list[dict[str, Any]] = []
    for entry in matching[:1]:
        value = entry.get("value")
        if isinstance(value, str) and len(value) > 40:
            value = value[:40]
            incomplete = True
        spdx_id = entry.get("spdxId")
        if isinstance(spdx_id, str) and len(spdx_id) > 40:
            spdx_id = None
            incomplete = True
        compacted.append({**entry, "value": value, "spdxId": spdx_id})
    return {"entries": compacted, "incomplete": incomplete}


def log_tail_lines(ctx: SharpitContext) -> list[dict[str, Any]]:
    """``LogLineDto[]``, oldest first; empty when the panel is disabled (no buffer)."""
    buffer = ctx.capture.log_tail
    return [] if buffer is None else buffer.recent()


def _live_activity_view(ctx: SharpitContext, query: str | None, limit: int | None) -> dict[str, Any]:
    """Parse qualifiers as BootUI ``McpAgentViews.ActivityFilter``; reject durable-only qualifiers explicitly. The
    tool serves the feed's default source (D-mcp-source)."""
    flt = ActivityFilter.of(query)
    report = activity.activity_report(
        ctx,
        flt.type,
        flt.severity,
        None,
        limit,
        flt.text,
        route=flt.route,
        run=flt.run,
        window_warning=flt != ActivityFilter(),  # McpAgentViews.java:249-256: any filter is set
    )
    if flt.namespace is not None or flt.application is not None or flt.instance is not None:
        report["entries"] = []
        report["warnings"] = [*report["warnings"], activity.DURABLE_HISTORY_UNAVAILABLE]
    return report


_BASE_TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_overview",
        "Return stable application identity and runtime context, including versions, active profiles, and "
        "sharpit status. Use this before interpreting other results.",
        _NONE,
        "overview",
        False,
        lambda c, _a: overview_dto(c.ctx, c.scope),
    ),
    Tool(
        "get_config",
        "Search effective configuration by name or displayed value and return a bounded result. Name "
        "search is relaxed-binding aware: it ignores case and treats `_` and `-` as `.`, so the "
        "dotted, kebab-case, and `UPPER_SNAKE_CASE` spellings of one property all find it — "
        "`sharpit.mcp.enabled` also finds a value supplied as the environment variable "
        "`SHARPIT_MCP_ENABLED`, which is enumerated under that literal name. Values are matched "
        "literally, and each row reports the exact name and source its property source published. "
        "In `page`, `total` counts every property before filtering while `matched` counts the "
        "query hits, so `matched: 0` means this query found nothing, not that the property is "
        "absent — retry with a shorter query before concluding it is unset. Secret-like "
        "configuration values are masked; prefer a narrow query.",
        _QUERY_LIMIT_OFFSET,
        "config",
        False,
        # BootUI McpAgentViews.config: the browser's completion metadata is dropped, every other key kept
        lambda c, a: {
            **config_report(c.ctx, a["query"], None, False, a["offset"], a["limit"]),
            "propertySuggestions": [],
        },
    ),
    Tool(
        "get_mappings",
        "Search request routes and handlers and return a bounded result, including the application's effective "
        "`basePath` prefix when configured. Use a path, HTTP concept, or handler name as the query when locating "
        "an endpoint.",
        _QUERY_LIMIT_OFFSET,
        "mappings",
        False,
        lambda c, a: mappings_flat(c.ctx, a["query"], a["offset"], a["limit"]),
    ),
    Tool(
        "get_loggers",
        "Search configured loggers by case-insensitive name and return their configured and effective "
        "levels, bounded by limit. Use to confirm actual logging levels before or after a code or "
        "configuration change.",
        _QUERY_LIMIT_OFFSET,
        "loggers",
        False,
        lambda _c, a: loggers_report(a["query"], a["offset"], a["limit"]),
    ),
    Tool(
        "get_beans",
        "Search FastAPI beans (dependency providers, middleware and the lifespan handler) by name or type and "
        "return a bounded result. Use this to verify runtime wiring, not as proof that a bean is exercised.",
        _QUERY_LIMIT_OFFSET,
        "beans",
        False,
        lambda c, a: beans_report(c.ctx, a["query"], None, a["offset"], a["limit"]),
    ),
    Tool(
        "get_http_exchanges",
        "Return a bounded, newest-first snapshot of the HTTP requests this application served: method, masked "
        "path and query, status, duration, response size and masked headers. sharpit's own requests are counted "
        "in `hiddenSelf`, not listed.",
        _LIMIT_ONLY,
        "http-exchanges",
        False,
        lambda c, a: http_exchanges_report(c.ctx, None, None, None, None, a["limit"]),
    ),
    Tool(
        "get_log_tail",
        "Return the latest buffered application log snapshot, oldest first. Messages are masked at capture, but logs "
        "are application-controlled and may contain sensitive data; use them only in the local diagnostic context.",
        _QUERY_LIMIT,
        "log-tail",
        False,
        lambda c, a: _log_tail_view(c.ctx, a["query"], a["limit"]),
    ),
    Tool(
        "get_exceptions",
        "List recent exception groups, newest first. Use a returned id with get_exception_detail for stack frames, "
        "causes, and individual occurrences. Without a caught-exceptions sensor, caughtInCode is null; "
        "insufficient and partial are evidence states, not findings. totalExceptions counts the occurrences in the "
        "retained groups, reset via CLI exceptions clear (clear_exceptions is refused over MCP).",
        _NONE,
        "exceptions",
        False,
        lambda c, _a: exceptions_report(c.ctx),
    ),
    Tool(
        "get_exception_detail",
        "Return stack frames, causes, and occurrences for one exact exception-group id obtained from get_exceptions "
        "or get_live_activity.",
        _ID,
        "exceptions",
        False,
        lambda c, a: exception_detail(c.ctx, a["id"]),
    ),
    Tool(
        "clear_exceptions",
        "Clear sharpit's bounded in-memory exception groups and occurrences. This does not suppress, handle, or "
        "change application exceptions.",
        _NONE,
        "exceptions",
        True,
        lambda c, _a: clear_exceptions(c.ctx),
    ),
    Tool(
        "get_sql_traces",
        "Return the current bounded SQL trace snapshot with statements and timings. Application SQL may contain "
        "sensitive values; correlate it locally with request or trace identifiers.",
        _QUERY_LIMIT,
        "sql-trace",
        False,
        lambda c, a: _sql_traces_view(c.ctx, a["query"], a["limit"]),
    ),
    Tool(
        "clear_sql_traces",
        "Clear the bounded in-memory SQL trace buffer and return the resulting report. This does not execute SQL or "
        "change whether trace recording is enabled.",
        _NONE,
        "sql-trace",
        True,
        lambda c, _a: _sql_trace_action(c.ctx, SqlTraceRecorder.clear),
    ),
    Tool(
        "pause_sql_trace_recording",
        "Pause SQL trace recording and return the resulting report. Existing buffered traces remain available until "
        "explicitly cleared.",
        _NONE,
        "sql-trace",
        True,
        lambda c, _a: _sql_trace_action(c.ctx, lambda r: r.set_recording(False)),
    ),
    Tool(
        "resume_sql_trace_recording",
        "Resume SQL trace recording and return the resulting report. This only affects sharpit's bounded local "
        "capture and does not execute SQL.",
        _NONE,
        "sql-trace",
        True,
        lambda c, _a: _resume_sql_trace(c.ctx),
    ),
    Tool(
        "get_live_activity",
        "Return a bounded, newest-first activity snapshot that merges HTTP requests, SQL statements and exceptions, "
        "correlated by request id. Use first when diagnosing one request.",
        _QUERY_LIMIT,
        "activity",
        False,
        lambda c, a: _live_activity_view(c.ctx, a["query"], a["limit"]),
    ),
    Tool(
        "get_alembic_migrations",
        "Return the Alembic migration history read from the revision files, oldest first, with each database's "
        "version as last read by the Alembic panel. Never connects to a database, imports a migration or runs "
        "env.py; `checkedAt` null means the database was not read yet.",
        _NONE,
        "alembic",
        False,
        lambda c, _a: alembic_report(c.ctx),
    ),
    Tool(
        "get_health",
        "Return the cached health tree (database pings and the application's own checks) with each component's "
        "status and masked details. Never runs a check: an UNKNOWN status means the checks have not run yet.",
        _NONE,
        "health",
        False,
        lambda c, _a: health_service(c.ctx).report(for_mcp=True),
    ),
    Tool(
        "get_database_connection_pools",
        "Return each registered SQLAlchemy engine's connection pool: settings and live counters (checked out, idle, "
        "total). Reads counters only; never borrows a connection. A pool class that keeps no statistics is listed as "
        "unavailable.",
        _NONE,
        "database-connection-pools",
        False,
        lambda c, _a: pools_report(c.ctx),
    ),
    Tool(
        "get_threads",
        "Return this process's threads with inferred states (RUNNABLE or WAITING) and stacks, plus the event loop's "
        "asyncio tasks with their await chains and the request each one serves. `limit` caps both lists. Code "
        "names and line numbers only: no local variables or argument values.",
        _QUERY_LIMIT,
        "threads",
        False,
        lambda c, a: threads_report(c.ctx, a["query"], None, None, a["limit"]),
        INVENTORY_DEFAULT_LIMIT,
    ),
    Tool(
        "get_vulnerabilities_report",
        "Return the Dependencies advisor's cached vulnerability report, or the local dependency inventory before the "
        "first scan, without contacting the configured vulnerability provider or any other network service. Inspect "
        "`scan.status`, `scan.message`, `coverage` and `scan.packagesSkipped` before interpreting absent findings. "
        "Partial results retain available evidence; UNKNOWN severity is not zero risk. Coverage describes the "
        "inventory provider's accounting, not shaded-library discovery or exploitability. Triage decisions are "
        "CycloneDX VEX statements: CONFIRMED stays active; ACCEPTED_RISK is not resolved and projects to VEX "
        "exploitable with will_not_fix; legacy DISMISSED has no inferred VEX state. Local licence evidence is "
        "informational and does not change vulnerability scoring; an empty or incomplete preview is not clearance. "
        "Each dependency retains at most one licence entry in this compact view. Lists dependencies with findings or "
        "unassessed candidates unless `query` is given (default limit 10), at most 5 advisories each. Query matches "
        "package names, versions, advisory IDs and aliases, licence values, SPDX identifiers, and categories.",
        _VULNERABILITIES_QUERY_LIMIT,
        "vulnerabilities",
        False,
        lambda c, a: _vulnerabilities_view(c.ctx, a["query"], a["limit"]),
        VULNERABILITIES_DEFAULT_LIMIT,
    ),
    Tool(
        "vulnerabilities_scan",
        "Run the Dependencies advisor's explicit vulnerability scan (OSV.dev by default) for known vulnerabilities "
        "in this application's dependencies and return severity-ranked findings. This sends package names/versions "
        "to the configured vulnerability provider and, when enabled, CVE ids to FIRST for optional EPSS enrichment; "
        "run only with approval. Check `scan.status`, `scan.message`, `coverage` and `scan.packagesSkipped`: partial "
        "or unknown evidence is not a clean result, and inventory coverage does not prove reachability. Fixed "
        "versions are supported affected-interval candidates, not verified installable upgrades. Verify "
        "compatibility before changing a dependency. EPSS is the highest available per-CVE probability, not a "
        "combined probability or severity; optional enrichment failure retains provider findings. Read the cached "
        "report with get_vulnerabilities_report without scanning again.",
        _NONE,
        "vulnerabilities",
        True,
        lambda c, _a: vulnerability_service(c.ctx).scan(),
    ),
    Tool(
        "get_rest_api_report",
        "Return the last completed REST API advisor report without starting a new endpoint scan. Use this cached "
        "evidence before deciding whether an active rest_api_scan is necessary. Its exposure inventory reports "
        "documentation and conservative authentication evidence for routes; unsupported or unknown evidence is "
        "marked partial or unavailable." + _ADVISOR_GUIDANCE,
        _NONE,
        "rest-api",
        False,
        lambda c, _a: rest_api_service(c.ctx).report(),
    ),
    Tool(
        "get_rest_api_rule_violations",
        "Read one page of retained violations for the exact rule id and cached report's violationDetails.scanId. "
        "This never starts a scan. Default offset 0 and limit 100; limit is capped at min(1000, transport "
        "max-results). Advance by page.returned while page.hasMore; page.total and page.matched count retained "
        "entries, not violationCount. If truncated, retention overflow or unavailable upstream details prevent a "
        "complete list. Verify each finding before changing code. Unknown rule returns 404; stale or missing "
        "snapshot returns 409: reread the cached report, not a new scan. On MCP -32003 byte-budget refusal, retry "
        "the same scanId and offset with a smaller limit; a refusal is not an empty or completed page.",
        _RULE_VIOLATIONS,
        "rest-api",
        False,
        _rest_api_violations,
    ),
    Tool(
        "rest_api_scan",
        "Actively inspect this application's routes and API design for correctness and maintainability risks. "
        "Capture the bounded API exposure inventory from FastAPI route metadata without making network requests. "
        "Read get_rest_api_report for details and verify recommendations against the public API contract."
        + _ADVISOR_GUIDANCE,
        _NONE,
        "rest-api",
        True,
        lambda c, _a: rest_api_service(c.ctx).scan(),
    ),
    # BootUI 2.2.0 capture tools, after the 0.2.0 catalogue
    Tool(
        "get_http_routes",
        "Return the HTTP routes this application served, grouped by method and route template, with request counts, "
        "status classes, errors and duration percentiles over the retained exchanges, ranked by requests, total time "
        "and p95 latency. A path no route matched is grouped by its masked path; query strings are never used.",
        _LIMIT_ONLY,
        "http-exchanges",
        False,
        lambda c, a: summarize_http_routes(c.ctx.capture.exchanges, limit=a["limit"]),
    ),
    Tool(
        "get_request_profile",
        "Open a profileable request or scheduled/message execution id from get_live_activity or a "
        "get_runtime_insights exemplar. Returns source=journal with the recorded timeline, route or execution label, "
        "authorizations, resources and touched metadata when retained, plus HTTP-exchange details when available; "
        "otherwise source=buffers with the HTTP-exchange profile (SQL N+1 groups, exceptionGroupId, and correlation "
        "tiers). An id neither retains is a tool error; available=false with source=none means the journal is off or "
        "the id cannot be profiled, and says why. Journal events follow panel visibility and exposure policy; do not "
        "infer absent work from a missing event. While relevant capture is held, lowFootprint identifies paused or "
        "partially paused evidence, not a quiet application; native statistics and Java-agent instrumentation may "
        "still run.",
        _ID,
        "activity",
        False,
        lambda c, a: activity.request_profile(c.ctx, a["id"]),
    ),
)

_BASE_COMMANDS = {  # CliCommandPaths.BY_TOOL, MVP rows
    "get_overview": "overview",
    "get_config": "config",
    "get_mappings": "mappings",
    "get_loggers": "loggers",
    "get_beans": "beans",
    "get_http_exchanges": "http exchanges",
    "get_http_routes": "http routes",
    "get_log_tail": "logs tail",
    "get_exceptions": "exceptions list",
    "get_exception_detail": "exceptions show",
    "clear_exceptions": "exceptions clear",
    "get_sql_traces": "sql traces",
    "clear_sql_traces": "sql clear",
    "pause_sql_trace_recording": "sql pause",
    "resume_sql_trace_recording": "sql resume",
    "get_live_activity": "activity",
    "get_request_profile": "request-profile",
    "get_alembic_migrations": "db alembic",
    "get_health": "health",
    "get_database_connection_pools": "db pools",
    "get_threads": "threads",
    "get_vulnerabilities_report": "vulnerabilities report",
    "vulnerabilities_scan": "vulnerabilities scan",
    "get_rest_api_report": "rest-api report",
    "get_rest_api_rule_violations": "rest-api violations",
    "rest_api_scan": "rest-api scan",
}

from sharpit.engine.panels04 import tool_definitions as _tool_definitions  # noqa: E402
from sharpit.engine.tools_lowfootprint import COMMANDS as _LOW_FOOTPRINT_COMMANDS  # noqa: E402
from sharpit.engine.tools_lowfootprint import tool_definitions as _low_footprint_definitions  # noqa: E402


def merge_lane_tools(
    base_tools: tuple[Tool, ...],
    base_commands: dict[str, str],
    lane_tools: tuple[Any, ...],
    lane_commands: dict[str, str],
) -> tuple[tuple[Tool, ...], dict[str, str]]:
    """Append the lanes' tools; a lane never shadows a tool name or CLI command key (raises at import)."""
    names = [t.name for t in (*base_tools, *lane_tools)]
    if clashes := sorted({n for n in names if names.count(n) > 1}):
        raise ValueError(f"lane tool name(s) collide with existing tools: {', '.join(clashes)}")
    if shadowed := sorted(set(lane_commands) & set(base_commands)):
        raise ValueError(f"lane CLI command(s) collide with existing ones: {', '.join(shadowed)}")
    return (*base_tools, *lane_tools), {**base_commands, **lane_commands}


_PANEL_04_TOOLS, _PANEL_04_COMMANDS = _tool_definitions()
_LOW_FOOTPRINT_TOOLS = _low_footprint_definitions(Tool)
TOOLS, COMMANDS = merge_lane_tools(
    _BASE_TOOLS,
    _BASE_COMMANDS,
    (*_PANEL_04_TOOLS, *_LOW_FOOTPRINT_TOOLS),
    {**_PANEL_04_COMMANDS, **_LOW_FOOTPRINT_COMMANDS},
)

from sharpit.engine.tool_dispatch import (  # noqa: E402, I001 - dispatcher imports the catalog built above
    ToolGate as ToolGate,
    advertised as advertised,
    call_tool as call_tool,
    cli_invoke as cli_invoke,
    cli_status as cli_status,
    tool_gate as tool_gate,
    tool_info as tool_info,
)
