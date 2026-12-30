"""The ``runtime-insights`` panel's tools (BootUI ``McpToolCatalog``): two reads of what ``InsightsService`` projects
from the journal, the read of the Profile resources session and its four actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sharpit.engine.collectors.insights.agent_view import (
    DEFAULT_LIMIT,
    Steps,
    UnknownObservation,
    agent_detail,
    agent_list,
)
from sharpit.engine.collectors.insights.profile import BaselineRefused, ResourceProfile, resource_profile
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.lowfootprint import LowFootprintService
from sharpit.engine.tools import (
    _ID,  # pyright: ignore[reportPrivateUsage]
    _NONE,  # pyright: ignore[reportPrivateUsage]
    _QUERY,  # pyright: ignore[reportPrivateUsage]
    CallContext,
    Tool,
    ToolCallError,
    low_footprint_resume_error,
)
from sharpit.settings import PanelSettings

_LIMIT_NOTE = (
    "Optional maximum number of items to return; default 8, capped by the SHARPIT_MCP_MAX_RESULTS server limit."
)
_QUERY_LIMIT: dict[str, Any] = {  # BootUI's QUERY_LIMIT row, whose schema carries this tool's default of 8
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Optional case-insensitive filter applied to the results."},
        "limit": {"type": "integer", "minimum": 1, "default": DEFAULT_LIMIT, "description": _LIMIT_NOTE},
    },
    "additionalProperties": False,
}


def _steps(call: CallContext) -> Steps:
    """Next steps name only tools this application advertises: in the catalogue, and their panel is enabled."""
    from sharpit.engine import tools

    panels = {tool.name: tool.panel for tool in tools.TOOLS}
    enabled = call.ctx.settings.panels
    return Steps(tools.COMMANDS, lambda name: name in panels and enabled.get(panels[name], PanelSettings()).enabled)


def _list(call: CallContext, args: dict[str, Any]) -> dict[str, Any]:
    return agent_list(insights_service(call.ctx).report(), args["query"], args["limit"], _steps(call))


def _show(call: CallContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return agent_detail(insights_service(call.ctx).insight(args["id"]), _steps(call))
    except UnknownObservation as exc:
        raise ToolCallError(str(exc), 404) from None


def _start(call: CallContext, _args: dict[str, Any]) -> dict[str, Any]:
    service = call.ctx.peek("low-footprint")
    if isinstance(service, LowFootprintService) and service.enabled:  # McpLowFootprint.BLOCKED
        raise low_footprint_resume_error("start_resource_profile")
    return resource_profile(call.ctx).start()


def _baseline(
    action: Callable[[ResourceProfile], dict[str, Any]],
) -> Callable[[CallContext, dict[str, Any]], dict[str, Any]]:
    def run(call: CallContext, _args: dict[str, Any]) -> dict[str, Any]:
        try:
            return action(resource_profile(call.ctx))
        except BaselineRefused as refused:
            raise ToolCallError(str(refused), 409) from None

    return run


TOOLS = (
    Tool(
        "get_runtime_insights",
        "Return what this run did that no single panel shows, compacted: coverage first, the checks that did not fully "
        "run, then at most limit (8) observations with an id, status, one sentence, counts, an exemplar request id for "
        "get_request_profile, a verify line, and whether the default list shows it. query is empty, all, new, "
        "security, diff, latency, an observation kind, or a route, table, bean, or class; past the limit, listed rows "
        "come first and every kind is listed once before any kind twice. The insufficient and partial counts cover "
        "every observation matching this query, including rows omitted by the limit. requests counts completed HTTP "
        "exchanges only: zero is not proof nothing ran when an observation names a request or execution, a non-HTTP "
        "limitation, or eviction says otherwise. A run-level observation with no exemplar does not. The empty query "
        "shares the panel's review-candidate default, which leaves routine time breakdowns, 4xx exception summaries, "
        "non-growing AI totals, and garbage collection and heap rows out; a limitation names each kind it left out "
        "with its count, and all, a kind, or a route lists them. An empty list means not exercised only when "
        "limitations say so. INSUFFICIENT, PARTIAL, NOT_APPLICABLE, and UNAVAILABLE are not successes. next names "
        "at most three follow-up calls, each a tool with its arguments and the equivalent sharpit command.",
        _QUERY_LIMIT,
        "runtime-insights",
        False,
        _list,
        DEFAULT_LIMIT,
    ),
    Tool(
        "get_runtime_insight",
        "Return one Runtime Insights observation by its id from get_runtime_insights, with every check to verify and "
        "at most 20 evidence rows. Drill down with get_request_profile on its exemplar request. An unknown or evicted "
        "id is a tool error naming get_runtime_insights, which lists the current ids; available=false with a reason "
        "means Runtime Insights is unavailable. The observation status is explicit: insufficient evidence and partial "
        "source coverage are not a clean result.",
        _ID,
        "runtime-insights",
        False,
        _show,
    ),
    Tool(
        "get_resource_profile",
        "Read Runtime Insights' Profile resources session state, route samples, and differential baseline comparison "
        "without starting a session. Returns state (IDLE, RUNNING, COMPLETED, FAILED, or UNAVAILABLE), sampler "
        "(sys._current_frames), samples of Python threads that were not waiting (cpuSamples), those outside a request, "
        "up to 20 sampled routes with top application frames, baselinePinned, and comparison against the PINNED or "
        "PREVIOUS_RECORDING baseline (per-route status GREW, SHRANK, NEW, GONE, or UNCHANGED, sample share delta, and "
        "hot frame changes). Optional query filters routes and comparison rows by route, frame, or status (grew, "
        "shrank, new, gone, unchanged). The numbers are statistical sample counts, never exact CPU or wall-clock "
        "time: a thread inside a C call counts whether it blocks or works. Work through SQLAlchemy's asyncio extension "
        "counts as outside a request. Allocated memory and thread pinning are not measured in Python: their keys are "
        "null, not zero.",
        _QUERY,
        "runtime-insights",
        False,
        lambda call, args: resource_profile(call.ctx).status(args["query"]),
    ),
    Tool(
        "start_resource_profile",
        "Start a bounded Profile resources session in Runtime Insights. An action: obtain explicit user approval "
        "before starting a session; refused while Runtime Insights or sharpit is read-only. Samples the stacks of "
        "Python threads that are not waiting, about every 50 ms, bounded by SHARPIT_RESOURCES_JFR_MAX_DURATION "
        "(default 30s), joined to requests when the session completes or stop_resource_profile ends it. There is no "
        "duration argument, and one session runs in the process at a time: a second start joins it. Poll "
        "get_resource_profile until state is COMPLETED after exercising the agreed workload, or call "
        "stop_resource_profile once the workload finishes. A later session is compared with the previous completed one "
        "unless a baseline was explicitly pinned with pin_resource_profile_baseline. Refused while low-footprint mode "
        "is active; call disable_low_footprint first with approval.",
        _NONE,
        "runtime-insights",
        True,
        _start,
    ),
    Tool(
        "stop_resource_profile",
        "Stop the running Profile resources session immediately and return its joined route samples and baseline "
        "comparison. An action: use with user approval to end a session started by start_resource_profile once the "
        "agreed workload finishes; refused while Runtime Insights or sharpit is read-only. Without a stop a session "
        "ends by itself after SHARPIT_RESOURCES_JFR_MAX_DURATION (default 30s).",
        _NONE,
        "runtime-insights",
        True,
        lambda call, _args: resource_profile(call.ctx).stop(),
    ),
    Tool(
        "pin_resource_profile_baseline",
        "Pin the latest completed Profile resources session as the baseline for differential comparison. An action: "
        "obtain user approval first; refused while Runtime Insights or sharpit is read-only, and refused as a tool "
        "error if no completed Profile resources session exists for this application yet. Later sessions compare "
        "against this pinned baseline until clear_resource_profile_baseline is called. It lives in the memory of the "
        "process: a restart or a reload clears it.",
        _NONE,
        "runtime-insights",
        True,
        _baseline(ResourceProfile.pin_baseline),
    ),
    Tool(
        "clear_resource_profile_baseline",
        "Clear any retained Profile resources baseline for this application. An action: ask the user for approval "
        "first; refused while Runtime Insights or sharpit is read-only. Idempotent when no baseline is retained.",
        _NONE,
        "runtime-insights",
        True,
        _baseline(ResourceProfile.clear_baseline),
    ),
)
COMMANDS = {
    "get_runtime_insights": "insights list",
    "get_runtime_insight": "insights show",
    "get_resource_profile": "resource-profile status",
    "start_resource_profile": "resource-profile start",
    "stop_resource_profile": "resource-profile stop",
    "pin_resource_profile_baseline": "resource-profile baseline pin",
    "clear_resource_profile_baseline": "resource-profile baseline clear",
}
