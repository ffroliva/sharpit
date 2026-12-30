"""Tool catalogue and ``call_tool`` (port of BootUI ``McpToolCatalog``, ``McpToolSchema``/``BootUiMcpService.schema``,
``McpArguments`` and ``McpDispatcher.callTool``).

Ported: the ``McpDispatcher.callTool`` gates that ``BootUiMcpServiceTests`` exercises through the codec (they are cited
here where the engine owns the behaviour, and again in ``test_mcp.py`` where the codec renders it).
Dropped, with reason:
- advisor-detail cases (``RULE_VIOLATIONS`` schema, ``scanId``/``offset`` paging, stale snapshots): the A10
  pentesting tools expose a report and bounded scan summary, not paged violations.
- ``McpDispatcher`` interrupt bookkeeping (``invocationState``): Python threads cannot be interrupted; the slot is
  released only when the worker finishes, so abandoned workers count against the cap
  (``test_timeout_releases_semaphore``).
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import safety
from conftest import SideEffectGuard
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.capture.exceptions import ExceptionStore
from sharpit.engine.collectors.config import config_report
from sharpit.engine.context import SharpitContext
from sharpit.engine.paging import BadRequest
from sharpit.engine.sensors.floor import AGENT_SENSOR_TOOLS
from sharpit.engine.singleflight import ActionBusy
from sharpit.engine.spi import AppInfo, ProviderInfo, RouteInfo
from sharpit.engine.sqltext import Dialect
from sharpit.engine.tools import (
    COMMANDS,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    SERVER_AT_CAPACITY,
    TOOL_TIMEOUT,
    TOOLS,
    CallContext,
    RpcError,
    Tool,
    ToolCallError,
    call_tool,
    tool_gate,
)
from sharpit.settings import PanelSettings, SharpitSettings, load_settings
from surface import catalogue_lane_tools

ACTIVATION = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())
LANES = safety.load()  # lane TOOL_SEEDS: arguments for tools this file's bare context cannot answer alone
NONE_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
LIMIT_DESCRIPTION = "Optional maximum number of items to return. Capped by the SHARPIT_MCP_MAX_RESULTS server limit."
QUERY_LIMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Optional case-insensitive filter applied to the results."},
        "limit": {"type": "integer", "minimum": 1, "description": LIMIT_DESCRIPTION},
    },
    "additionalProperties": False,
}
QUERY_LIMIT_OFFSET_SCHEMA: dict[str, Any] = {
    **QUERY_LIMIT_SCHEMA,
    "properties": {**QUERY_LIMIT_SCHEMA["properties"], "offset": {"type": "integer", "minimum": 0, "default": 0}},
}
VULNERABILITIES_QUERY_LIMIT_SCHEMA = {
    **QUERY_LIMIT_SCHEMA,
    "properties": {
        **QUERY_LIMIT_SCHEMA["properties"],
        "query": {
            "type": "string",
            "description": (
                "Optional case-insensitive filter for package names, versions, advisory IDs, aliases, licence values, "
                "SPDX identifiers, and licence categories."
            ),
        },
    },
}

LIMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"limit": QUERY_LIMIT_SCHEMA["properties"]["limit"]},
    "additionalProperties": False,
}
ID_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "description": "Exact identifier of the resource to fetch."}},
    "required": ["id"],
    "additionalProperties": False,
}
RULE_VIOLATIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Exact identifier of the resource to fetch.", "minLength": 1},
        "scanId": {
            "type": "string",
            "minLength": 1,
            "description": "The cached report's violationDetails.scanId. Never starts a scan.",
        },
        "offset": {"type": "integer", "minimum": 0, "default": 0},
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
BOOTUI_TOOLS = json.loads((Path(__file__).parents[1] / "fixtures" / "bootui_tools_0_2_0.json").read_text("utf-8"))
RELEASE_TOOLS = (
    "get_http_exchanges",
    "get_log_tail",
    "get_exceptions",
    "get_exception_detail",
    "get_sql_traces",
    "get_live_activity",
    "get_alembic_migrations",
    "get_health",
    "get_database_connection_pools",
    "get_threads",
    "get_rest_api_report",
    "get_rest_api_rule_violations",
)  # each 0.2.0 task adds the tools it builds


# BootUI 2.2.0 McpToolCatalog: these schemas moved on from the 0.2.0 fixture (contract 0.4 drift §§10, 13, 14)
SCHEMAS_2_2_0 = {
    "get_log_tail": QUERY_LIMIT_SCHEMA,
    "get_sql_traces": QUERY_LIMIT_SCHEMA,
    "get_live_activity": QUERY_LIMIT_SCHEMA,
    "get_vulnerabilities_report": VULNERABILITIES_QUERY_LIMIT_SCHEMA,  # licence terms are searchable
}


class FakeIntrospector:
    def app_info(self) -> AppInfo:
        return AppInfo("demo", "FastAPI", "0.115.0", None)

    def routes(self) -> list[RouteInfo]:
        return [RouteInfo(("GET",), "/pets", "app:pets", None, "application/json", None, "pets")]

    def providers(self) -> list[ProviderInfo]:
        return []


def _ctx(**options: Any) -> SharpitContext:
    settings = load_settings({"config_scan": False, **options}, {})
    ctx = SharpitContext(settings, ACTIVATION, FakeIntrospector())
    if settings.agent_sensors:
        from sharpit.engine.capture.journal import RuntimeJournal
        from sharpit.engine.collectors.sideeffects.arming import arm_sensors

        journal = ctx.capture.journal = RuntimeJournal()
        arm_sensors(ctx, journal)
    return ctx


def _call(ctx: SharpitContext, scope: dict[str, Any] | None = None) -> CallContext:
    return CallContext(ctx, scope or {})


def _tool(name: str, handler: Callable[[CallContext, dict[str, Any]], dict[str, Any]], **kw: Any) -> Tool:
    fields: dict[str, Any] = {"input_schema": NONE_SCHEMA, "panel": "overview", "action": False, **kw}
    return Tool(name, f"{name} description", fields["input_schema"], fields["panel"], fields["action"], handler)


def test_catalogue_names_panels_actions_and_schemas():
    # ported: McpToolCatalog ENTRIES (the 24 0.2.0 rows plus the 2.2.0 capture tools, panel and action names)
    rows = [(t.name, t.panel, t.action, t.input_schema) for t in TOOLS]
    assert rows[26:] == [
        *((t.name, t.panel, t.action, t.input_schema) for t in catalogue_lane_tools()),
        ("get_low_footprint", "live-memory", False, NONE_SCHEMA),
        ("enable_low_footprint", "live-memory", True, NONE_SCHEMA),
        ("disable_low_footprint", "live-memory", True, NONE_SCHEMA),
    ]
    assert rows[:26] == [
        ("get_overview", "overview", False, NONE_SCHEMA),
        ("get_config", "config", False, QUERY_LIMIT_OFFSET_SCHEMA),
        ("get_mappings", "mappings", False, QUERY_LIMIT_OFFSET_SCHEMA),
        ("get_loggers", "loggers", False, QUERY_LIMIT_OFFSET_SCHEMA),
        ("get_beans", "beans", False, QUERY_LIMIT_OFFSET_SCHEMA),
        ("get_http_exchanges", "http-exchanges", False, LIMIT_SCHEMA),
        ("get_log_tail", "log-tail", False, QUERY_LIMIT_SCHEMA),
        ("get_exceptions", "exceptions", False, NONE_SCHEMA),
        ("get_exception_detail", "exceptions", False, ID_SCHEMA),
        ("clear_exceptions", "exceptions", True, NONE_SCHEMA),
        ("get_sql_traces", "sql-trace", False, QUERY_LIMIT_SCHEMA),
        ("clear_sql_traces", "sql-trace", True, NONE_SCHEMA),
        ("pause_sql_trace_recording", "sql-trace", True, NONE_SCHEMA),
        ("resume_sql_trace_recording", "sql-trace", True, NONE_SCHEMA),
        ("get_live_activity", "activity", False, QUERY_LIMIT_SCHEMA),
        ("get_alembic_migrations", "alembic", False, NONE_SCHEMA),
        ("get_health", "health", False, NONE_SCHEMA),
        ("get_database_connection_pools", "database-connection-pools", False, NONE_SCHEMA),
        ("get_threads", "threads", False, QUERY_LIMIT_SCHEMA),
        ("get_vulnerabilities_report", "vulnerabilities", False, VULNERABILITIES_QUERY_LIMIT_SCHEMA),
        ("vulnerabilities_scan", "vulnerabilities", True, NONE_SCHEMA),
        ("get_rest_api_report", "rest-api", False, NONE_SCHEMA),
        ("get_rest_api_rule_violations", "rest-api", False, RULE_VIOLATIONS_SCHEMA),
        ("rest_api_scan", "rest-api", True, NONE_SCHEMA),
        ("get_http_routes", "http-exchanges", False, LIMIT_SCHEMA),
        ("get_request_profile", "activity", False, ID_SCHEMA),
    ]


def test_call_tool_uses_facade_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine import tools as facade

    expected = _tool("get_facade_tool", lambda _call, _args: {"facade": True})
    monkeypatch.setattr(facade, "TOOLS", (expected,))

    result = facade.call_tool(_call(_ctx()), expected.name, {}, via="mcp")

    assert result == {"facade": True}


def test_call_tool_uses_the_given_tool_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # replaces test_call_tool_uses_facade_tool_gate: the double now has the real ToolGate's max_results
    from sharpit.engine import tools as facade

    expected = _tool("get_facade_gate", lambda _call, _args: {"gate": True})
    calls: list[str] = []

    class Gate:
        max_results = 200

        def run(self, name: str, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
            calls.append(name)
            return operation()

    monkeypatch.setattr(facade, "tool_gate", lambda _ctx, _via: Gate())

    result = facade.call_tool(_call(_ctx()), expected.name, {}, via="mcp", tools=(expected,))

    assert result == {"gate": True}
    assert calls == [expected.name]


@pytest.mark.parametrize("error", [SystemExit(23), asyncio.CancelledError()])
def test_tool_gate_propagates_base_exceptions_unchanged(error: BaseException) -> None:
    from sharpit.engine.tool_dispatch import ToolGate

    gate = ToolGate(max_results=10, max_concurrent=1, timeout=1)

    try:
        gate.run("raises_base_exception", lambda: (_ for _ in ()).throw(error))
    except BaseException as raised:
        assert raised is error
    else:
        raise AssertionError("ToolGate did not propagate the handler's BaseException")


def test_descriptions_ported_with_names_substituted():
    # ported: McpToolDescriptions.COMMON / springDescription (BootUI -> sharpit; get_beans, get_config adapted)
    by_name = {t.name: t.description for t in TOOLS}
    assert by_name["get_overview"] == (
        "Return stable application identity and runtime context, including versions, active profiles, and "
        "sharpit status. Use this before interpreting other results."
    )
    assert by_name["get_loggers"].startswith("Search configured loggers by case-insensitive name")
    assert by_name["get_vulnerabilities_report"].startswith(
        "Return the Dependencies advisor's cached vulnerability report"
    )
    assert "findings or unassessed candidates" in by_name["get_vulnerabilities_report"]
    assert "Lists vulnerable dependencies only" not in by_name["get_vulnerabilities_report"]
    assert by_name["vulnerabilities_scan"].startswith(
        "Run the Dependencies advisor's explicit vulnerability scan (OSV.dev by default)"
    )
    assert "sends package names/versions to the configured vulnerability provider" in by_name["vulnerabilities_scan"]
    assert "without contacting the configured vulnerability provider" in by_name["get_vulnerabilities_report"]
    assert by_name["get_rest_api_report"].startswith("Return the last completed REST API advisor report")
    assert by_name["get_rest_api_rule_violations"].startswith("Read one page of retained violations")
    assert by_name["rest_api_scan"].startswith("Actively inspect this application's routes")
    assert "SHARPIT_MCP_ENABLED" in by_name["get_config"]
    assert all("BootUI" not in d and "bootui" not in d and "Spring" not in d for d in by_name.values())


@pytest.mark.parametrize("name", RELEASE_TOOLS)
def test_mcp_schema_matches_bootui(name: str):
    # BootUI bootui-tools.json names, commands, panels and schema kinds; BootUiMcpService.schema renders inputSchema
    entry = next(t for t in BOOTUI_TOOLS["tools"] if t.get("sharpitName", t["name"]) == name)
    tool = next(t for t in TOOLS if t.name == name)
    expected = json.loads(json.dumps(entry["inputSchema"]).replace("bootui.mcp.max-results", "SHARPIT_MCP_MAX_RESULTS"))
    assert tool.input_schema == SCHEMAS_2_2_0.get(name, expected)
    assert (tool.panel, tool.action) == (entry.get("sharpitPanel", entry["panel"]), entry["action"])
    assert COMMANDS[name] == entry.get("sharpitCommand", entry["command"])
    assert "Spring" not in tool.description
    assert "JVM" not in tool.description


def test_bootui_tools_fixture_holds_the_release():
    assert len(BOOTUI_TOOLS["tools"]) == 12
    assert len(BOOTUI_TOOLS["bootuiToolsCommit"]) == 40


def test_every_action_tool_references_an_action_capable_panel():
    # ported: McpToolCatalog.Entry constructor ("MCP action tool ... must reference an action-capable panel")
    from sharpit.engine.panels import PANELS

    capable = {p.id for p in PANELS if p.action_capable}
    assert all(t.panel in capable for t in TOOLS if t.action)


def test_mcp_call_action_tool_unknown_32602():
    # new: BootUI actions other than pentest_scan remain CLI-only
    request = _call(_ctx())
    with pytest.raises(RpcError) as exc:
        call_tool(request, "vulnerabilities_scan", {}, via="mcp")
    assert (exc.value.code, exc.value.message) == (INVALID_PARAMS, "Unknown tool: vulnerabilities_scan")


def test_bootui_pentest_scan_is_the_mcp_action_tool():
    tool = Tool("pentest_scan", "scan", NONE_SCHEMA, "pentesting", True, lambda _call, _args: {"scan": True})

    assert call_tool(_call(_ctx()), "pentest_scan", {}, via="mcp", tools=(tool,)) == {"scan": True}


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        (None, {}, "Missing tool name"),  # ported: McpDispatcher.callTool missing name
        ("", {}, "Missing tool name"),
        ("does_not_exist", {}, "Unknown tool: does_not_exist"),  # ported: BootUiMcpServiceTests.unknownTool...
        ("get_overview", "invalid", "Tool arguments must be an object"),  # ported: toolCallRejectsNonObject...
        ("get_overview", None, "Tool arguments must be an object"),
        ("get_overview", {"extra": True}, "Unexpected tool argument: extra"),  # ported: ...UnexpectedArguments
        ("get_overview", {"b": 1, "a": 2}, "Unexpected tool arguments: a, b"),
        ("get_config", {"query": 1}, "Argument 'query' must be a string"),
        ("get_config", {"query": None}, "Argument 'query' must be a string"),
        ("get_config", {"id": "x"}, "Unexpected tool argument: id"),  # get_config takes no id (Task 4 ruling)
        ("get_exception_detail", {"id": 1}, "Argument 'id' must be a string"),  # id is type-checked first
        ("get_config", {"scanId": "x"}, "Unexpected tool argument: scanId"),  # only the violations tool takes scanId
        ("get_config", {"limit": "5"}, "Argument 'limit' must be an integer"),
        ("get_config", {"limit": True}, "Argument 'limit' must be an integer"),
        ("get_config", {"limit": 1.5}, "Argument 'limit' must be an integer"),
        ("get_config", {"limit": 2**31}, "Argument 'limit' must be an integer"),
        ("get_config", {"limit": 0}, "Argument 'limit' must be at least 1"),  # ported: rejectsNonPositiveLimit
        ("get_config", {"scanId": 1}, "Unexpected tool argument: scanId"),
        ("get_log_tail", {"offset": 1}, "Unexpected tool argument: offset"),
        ("get_config", {"offset": -1}, "Argument 'offset' must be at least 0"),
        ("get_mappings", {"offset": "1"}, "Argument 'offset' must be an integer"),
        ("get_rest_api_rule_violations", {"scanId": "x"}, "Missing required argument: id"),
        ("get_rest_api_rule_violations", {"id": "RAPI-MAP-001"}, "Missing required argument: scanId"),
        ("get_rest_api_rule_violations", {"id": "RAPI-MAP-001", "scanId": " "}, "Missing required argument: scanId"),
        ("get_rest_api_rule_violations", {"id": "RAPI-MAP-001", "scanId": 1}, "Argument 'scanId' must be a string"),
        (
            "get_rest_api_rule_violations",
            {"id": "R", "scanId": "x", "offset": -1},
            "Argument 'offset' must be at least 0",
        ),
        (
            "get_rest_api_rule_violations",
            {"id": "R", "scanId": "x", "offset": "1"},
            "Argument 'offset' must be an integer",
        ),
        ("get_rest_api_rule_violations", {"id": "R", "scanId": "x", "limit": 0}, "Argument 'limit' must be at least 1"),
    ],
)
def test_invalid_params(name: Any, args: Any, message: str):
    request = _call(_ctx())
    with pytest.raises(RpcError) as exc:
        call_tool(request, name, args, via="mcp")
    assert (exc.value.code, exc.value.message) == (INVALID_PARAMS, message)


def test_disabled_panel_is_an_in_band_refusal():
    # ported: BootUiMcpServiceTests.toolsCallOnDisabledPanelReturnsInBandError
    ctx = _ctx(panels={"overview": PanelSettings(enabled=False)})
    request = _call(ctx)
    with pytest.raises(ToolCallError) as exc:
        call_tool(request, "get_overview", {}, via="mcp")
    assert (exc.value.message, exc.value.status) == ("Panel is disabled via SHARPIT_PANELS_OVERVIEW_ENABLED=false", 403)


def test_action_tool_on_read_only_panel_is_refused():
    # ported: BootUiMcpServiceTests.actionToolOnReadOnlyPanelIsRefused
    ctx = _ctx(panels={"vulnerabilities": PanelSettings(read_only=True)})
    request = _call(ctx)
    with pytest.raises(ToolCallError) as exc:
        call_tool(request, "vulnerabilities_scan", {}, via="cli")
    assert exc.value.message == "Panel is read-only via SHARPIT_PANELS_VULNERABILITIES_READ_ONLY=true"
    assert exc.value.status == 403


def test_action_tool_refused_under_global_read_only():
    # adapted: BootUiMcpServiceTests.actionToolOnReadOnlyPanelIsRefused (global SHARPIT_READ_ONLY)
    request = _call(_ctx(read_only=True))
    with pytest.raises(ToolCallError) as exc:
        call_tool(request, "vulnerabilities_scan", {}, via="cli")
    assert exc.value.message == "sharpit is read-only via SHARPIT_READ_ONLY=true"


def test_read_tool_on_read_only_panel_still_succeeds():
    # ported: BootUiMcpServiceTests.readToolOnReadOnlyPanelStillSucceeds
    ctx = _ctx(read_only=True, panels={"overview": PanelSettings(read_only=True)})
    assert call_tool(_call(ctx), "get_overview", {}, via="mcp")["applicationName"] == "demo"


def test_limit_defaults_to_and_is_capped_by_max_results_per_via():
    # ported: McpArguments.normalize (limit default and cap; query trimmed, blank -> null)
    seen: list[dict[str, Any]] = []
    tool = _tool("get_x", lambda _c, a: seen.append(a) or {}, input_schema=QUERY_LIMIT_SCHEMA)
    ctx = _ctx(mcp_max_results=5, cli_max_results=7)
    call_tool(_call(ctx), "get_x", {}, via="mcp", tools=(tool,))
    call_tool(_call(ctx), "get_x", {"limit": 50, "query": "  "}, via="mcp", tools=(tool,))
    call_tool(_call(ctx), "get_x", {"limit": 3, "query": " pets "}, via="cli", tools=(tool,))
    call_tool(_call(ctx), "get_x", {"limit": 50}, via="cli", tools=(tool,))
    assert seen == [
        {"query": None, "limit": 5},
        {"query": None, "limit": 5},
        {"query": "pets", "limit": 3},
        {"query": None, "limit": 7},
    ]


def _mapping_page(ctx: SharpitContext, **args: Any) -> dict[str, Any]:
    return call_tool(_call(ctx), "get_mappings", args, via="cli")


def test_offset_pages_join_to_the_whole_list():
    ctx = _ctx()
    whole = _mapping_page(ctx)["mappings"]
    first = _mapping_page(ctx, limit=1)["mappings"]
    rest = _mapping_page(ctx, offset=1)["mappings"]
    assert first + rest == whole


def test_offset_past_the_end_is_an_empty_page():
    page = _mapping_page(_ctx(), offset=10_000)
    assert page["mappings"] == []


# adapted: CliService.parseArguments (a present argument that is not an integer is refused, null included)
@pytest.mark.parametrize("argument", ["offset", "limit"])
@pytest.mark.parametrize("tool", ["get_config", "get_mappings", "get_loggers", "get_beans"])
def test_a_null_page_argument_is_refused(tool: str, argument: str):
    message = ""
    try:
        call_tool(_call(_ctx()), tool, {argument: None}, via="mcp")
    except RpcError as error:
        message = str(error)
    assert message == f"Argument '{argument}' must be an integer"


def test_a_null_offset_is_refused_by_a_violations_tool():
    message = ""
    try:
        call_tool(_call(_ctx()), "get_rest_api_rule_violations", {"id": "r", "scanId": "s", "offset": None}, via="mcp")
    except (RpcError, ToolCallError) as error:
        message = str(error)
    assert message == "Argument 'offset' must be an integer"


def test_handlers_return_the_rest_dtos():
    # adapted: BootUiMcpTools (each tool returns the panel's REST DTO)
    ctx = _ctx()
    mappings = call_tool(_call(ctx), "get_mappings", {"query": "pets"}, via="mcp")
    assert [m["pattern"] for m in mappings["mappings"]] == ["/pets"]
    assert mappings["page"]["limit"] == 200
    assert "loggers" in call_tool(_call(ctx), "get_loggers", {"limit": 1}, via="mcp")
    assert "beans" in call_tool(_call(ctx), "get_beans", {}, via="mcp")


def test_overview_tool_uses_request_scope():
    # adapted: BootUiMcpTools.overview (request port and context path, from the ASGI scope)
    scope = {"server": ("127.0.0.1", 8123), "app_root_path": "/host", "root_path": "/host/sharpit"}
    dto = call_tool(_call(_ctx(), scope), "get_overview", {}, via="mcp")
    assert (dto["serverPort"], dto["contextPath"]) == (8123, "/host")


def test_action_busy_is_an_in_band_conflict():
    # ported: McpDispatcher.callTool ActionBusyException -> ToolCallError(ACTION_BUSY)
    def busy(_c: CallContext, _a: dict[str, Any]) -> dict[str, Any]:
        raise ActionBusy("vulnerabilities-scan", "vulnerabilities-scan")

    tool = _tool("scan_x", busy, panel="vulnerabilities", action=True)
    request = _call(_ctx())
    with pytest.raises(ToolCallError) as exc:
        call_tool(request, "scan_x", {}, via="cli", tools=(tool,))
    assert exc.value.status == 409
    assert exc.value.message == str(ActionBusy("vulnerabilities-scan", "vulnerabilities-scan"))


def test_tool_client_error_is_in_band():
    # ported: BootUiMcpServiceTests.toolClientErrorIsRenderedInBandInsteadOfAnInternalError (BadRequest is the
    # sharpit client error, as McpToolClientException is BootUI's)
    def bad(_c: CallContext, _a: dict[str, Any]) -> dict[str, Any]:
        raise BadRequest("exception does-not-exist not found")

    request = _call(_ctx())
    handler_tool = _tool("get_x", bad)
    with pytest.raises(ToolCallError) as exc:
        call_tool(request, "get_x", {}, via="mcp", tools=(handler_tool,))
    assert (exc.value.message, exc.value.status) == ("exception does-not-exist not found", 400)


def test_unexpected_failure_is_internal_error_without_details(caplog: pytest.LogCaptureFixture):
    # ported: BootUiMcpServiceTests.toolHandlerExceptionReturnsCanonicalInternalErrorWithoutSensitiveDetails
    failure = RuntimeError("token=ghp_secret jdbc:mysql://localhost/private")

    def boom(_c: CallContext, _a: dict[str, Any]) -> dict[str, Any]:
        raise failure

    request = _call(_ctx())
    handler_tool = _tool("get_x", boom)
    with pytest.raises(RpcError) as exc:
        call_tool(request, "get_x", {}, via="mcp", tools=(handler_tool,))
    assert (exc.value.code, exc.value.message) == (INTERNAL_ERROR, "Internal error")
    reported = [r for r in caplog.records if r.exc_info and r.exc_info[1] is failure]
    assert len(reported) == 1


def _blocking_tool(release: threading.Event, workers: list[threading.Thread]) -> Tool:
    def block(_c: CallContext, _a: dict[str, Any]) -> dict[str, Any]:
        workers.append(threading.current_thread())
        release.wait(5)
        return {"slow": True}

    return _tool("get_slow", block)


def test_capacity_refusal_32001():
    # ported: McpDispatcher.callTool semaphore tryAcquire -> SERVER_AT_CAPACITY
    release, workers = threading.Event(), list[threading.Thread]()
    tools = (_blocking_tool(release, workers), _tool("get_fast", lambda _c, _a: {"fast": True}))
    ctx = _ctx(mcp_max_concurrent_calls=1)
    first = threading.Thread(target=lambda: call_tool(_call(ctx), "get_slow", {}, via="mcp", tools=tools))
    first.start()
    try:
        while not workers:
            threading.Event().wait(0.01)
        request = _call(ctx)
        with pytest.raises(RpcError) as exc:
            call_tool(request, "get_fast", {}, via="mcp", tools=tools)
        assert (exc.value.code, exc.value.message) == (
            SERVER_AT_CAPACITY,
            "MCP server is at capacity; try again shortly.",
        )
        assert tool_gate(ctx, "mcp").snapshot()["capacityRefusals"] == 1
        assert tool_gate(ctx, "cli").snapshot()["capacityRefusals"] == 0  # CLI has its own slots and counters
    finally:
        release.set()
        first.join(5)
        for worker in workers:
            worker.join(5)
    assert not first.is_alive()
    assert not any(w.is_alive() for w in workers)


def test_timeout_releases_semaphore():
    # new: brief ruling (Python cannot cancel the worker); the abandoned worker keeps its slot until it finishes
    release, workers = threading.Event(), list[threading.Thread]()
    tools = (_blocking_tool(release, workers), _tool("get_fast", lambda _c, _a: {"fast": True}))
    ctx = _ctx(mcp_max_concurrent_calls=2, mcp_execution_timeout="50ms")
    try:
        request = _call(ctx)
        with pytest.raises(RpcError) as exc:
            call_tool(request, "get_slow", {}, via="mcp", tools=tools)
        assert (exc.value.code, exc.value.message) == (TOOL_TIMEOUT, "MCP tool execution timed out")
        assert workers[0].is_alive()  # the abandoned worker still runs and holds one of the two slots
        assert call_tool(_call(ctx), "get_fast", {}, via="mcp", tools=tools) == {"fast": True}
        assert tool_gate(ctx, "mcp").snapshot()["timeouts"] == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
    assert not any(w.is_alive() for w in workers)
    assert tool_gate(ctx, "mcp")._slots._value == 2  # pyright: ignore[reportPrivateUsage]  # late finish: no 2nd release


def test_abandoned_workers_bound_capacity():
    # new: review ruling (timed-out workers still count against max_concurrent until they finish)
    release, workers = threading.Event(), list[threading.Thread]()
    tools = (_blocking_tool(release, workers), _tool("get_fast", lambda _c, _a: {"fast": True}))
    ctx = _ctx(mcp_max_concurrent_calls=2, mcp_execution_timeout="50ms")
    try:
        for _ in range(2):
            request = _call(ctx)
            with pytest.raises(RpcError) as timed_out:
                call_tool(request, "get_slow", {}, via="mcp", tools=tools)
            assert timed_out.value.code == TOOL_TIMEOUT
        request = _call(ctx)
        with pytest.raises(RpcError) as refused:
            call_tool(request, "get_fast", {}, via="mcp", tools=tools)
        assert (refused.value.code, refused.value.message) == (
            SERVER_AT_CAPACITY,
            "MCP server is at capacity; try again shortly.",
        )
        assert tool_gate(ctx, "mcp").snapshot()["capacityRefusals"] == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
    assert not any(w.is_alive() for w in workers)
    assert call_tool(_call(ctx), "get_fast", {}, via="mcp", tools=tools) == {"fast": True}  # finished: not abandoned


def test_cap_counts_running_and_abandoned_together():
    # code review #5: one abandoned worker plus one running call fill a cap of 2, so a third call is refused
    release, workers = threading.Event(), list[threading.Thread]()
    tools = (_blocking_tool(release, workers), _tool("get_fast", lambda _c, _a: {"fast": True}))
    ctx = _ctx(mcp_max_concurrent_calls=2, mcp_execution_timeout="300ms")
    running = threading.Thread(target=lambda: call_tool(_call(ctx), "get_slow", {}, via="mcp", tools=tools))
    try:
        request = _call(ctx)
        with pytest.raises(RpcError):
            call_tool(request, "get_slow", {}, via="mcp", tools=tools)  # times out: abandoned
        running.start()
        while len(workers) < 2:
            threading.Event().wait(0.01)
        request = _call(ctx)
        with pytest.raises(RpcError) as refused:
            call_tool(request, "get_fast", {}, via="mcp", tools=tools)
        assert refused.value.code == SERVER_AT_CAPACITY
    finally:
        release.set()
        running.join(5)
        for worker in workers:
            worker.join(5)
    assert tool_gate(ctx, "mcp")._slots._value == 2  # pyright: ignore[reportPrivateUsage]  # every slot came back


@pytest.mark.parametrize("name", [t.name for t in TOOLS if not t.action])
def test_mcp_tools_no_side_effects(
    name: str, no_side_effects: SideEffectGuard, tmp_state_dir: Path, recorded_audit_hook: list[Any]
):
    # new: brief ruling (no socket, file, logger level or os.environ change)
    extra: dict[str, Any] = {}
    if name in AGENT_SENSOR_TOOLS:
        extra["agent_sensors"] = ("files",)
    ctx = _ctx(state_dir=str(tmp_state_dir), **extra)
    arguments = _mcp_arguments(name, ctx)
    no_side_effects.rebaseline()
    result = call_tool(_call(ctx, {"server": ("127.0.0.1", 8000)}), name, arguments, via="mcp")
    assert isinstance(result, dict)


def _mcp_arguments(name: str, ctx: SharpitContext) -> dict[str, Any]:
    """A tool's required arguments, seeded into ``ctx``."""
    arguments: dict[str, Any] = {}
    if name == "get_exception_detail":  # the one tool with a required argument: the id of a recorded exception
        store = ctx.capture.exceptions = ExceptionStore(10, 5, 20, ctx.masker, application=lambda: None)
        try:
            raise RuntimeError("for the detail")
        except RuntimeError as exc:
            store.record(exc, "log", None, "test")
        arguments = {"id": store.report()["groups"][0]["id"]}
    if (seed := LANES.tool_seeds.get(name)) is not None:  # e.g. get_rest_api_rule_violations: a cached scan's id
        arguments = seed(ctx)
    return arguments


def test_settings_default_mcp_off():
    # new: brief ruling (MCP is OFF by default)
    assert SharpitSettings().mcp_enabled == "OFF"


# ported: McpAgentViewsTests.configDropsOnlyThePropertySuggestions (BootUI 2.2.0 McpAgentViews.config)
def test_mcp_config_drops_only_the_property_suggestions():
    from pydantic import Field
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class App(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="D1_APP_")
        api_url: str | None = Field(None, description="Upstream API")  # unset: a suggestion, not a property

    settings = load_settings({"config_scan": False}, {})
    ctx = SharpitContext(settings, ACTIVATION, FakeIntrospector(), app_settings=(App(),))
    http = config_report(ctx, None, None, False, None, None)
    assert http["propertySuggestions"]  # the browser's search box still completes from them
    view = call_tool(_call(ctx), "get_config", {}, via="mcp")
    assert view["propertySuggestions"] == []
    assert view["activeProfiles"] == http["activeProfiles"]
    assert view["sources"] == http["sources"]
    assert view["page"]["total"] == http["page"]["total"]
    cli = call_tool(_call(ctx), "get_config", {}, via="cli")
    assert cli["propertySuggestions"] == []  # BootUI's CLI shares the MCP dispatcher and tool handlers


def test_lane_tool_seeds_reach_the_mcp_sweep(
    tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # coordinator fix 0.5.0: a lane's TOOL_SEEDS build a tool's arguments over this file's bare context
    name = f"seedpkg_{uuid.uuid4().hex[:8]}"
    (tmp_path / name).mkdir()
    (tmp_path / name / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / name / "test_c_probe_safety.py").write_text(
        'TOOL_SEEDS = {"get_overview": lambda ctx: {"ctx": ctx}}\n', encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(globals(), "LANES", safety.load(name))
    ctx = _ctx(state_dir=str(tmp_state_dir))

    assert _mcp_arguments("get_overview", ctx) == {"ctx": ctx}


def test_mcp_sql_traces_and_log_tail_accept_query_and_limit_with_page_metadata(monkeypatch: pytest.MonkeyPatch):
    # ported: McpAgentViewsTests.sqlTracesAndLogTailFilterAndPage
    from sharpit.engine import tools as facade
    from sharpit.engine.capture.logtail import LogTailBuffer
    from sharpit.engine.capture.sqltrace import SqlTraceRecorder

    ctx = _ctx()
    recorder = SqlTraceRecorder(ctx.masker)
    for sql in ("select * from orders", "select * from pets", "select id from orders"):
        recorder.record(sql, duration_ns=1_000, thread="main", connection_id="c1", dialect=Dialect.POSTGRESQL)
    ctx.capture.sql_trace = recorder
    monkeypatch.setattr(facade, "sql_trace_unavailable_reason", lambda _ctx: None)
    traces = call_tool(_call(ctx), "get_sql_traces", {"query": "orders", "limit": 1}, via="mcp")
    assert traces.get("page") == {"total": 3, "matched": 2, "offset": 0, "limit": 1, "returned": 1, "hasMore": True}
    assert [e["sql"] for e in traces["entries"]] == ["select id from orders"], "newest first, filtered, limited"
    buffer = LogTailBuffer(10, 1 << 20)
    for n in range(3):
        line = {"timestamp": n, "level": "INFO", "logger": "app", "message": f"line {n}", "thread": "main"}
        buffer.append({**line, "messageOmitted": False})
    ctx.capture.log_tail = buffer
    tail = call_tool(_call(ctx), "get_log_tail", {"query": "line", "limit": 2}, via="mcp")
    assert [entry["message"] for entry in tail["entries"]] == ["line 1", "line 2"], "the newest lines, oldest first"
    assert tail.get("page", {}).get("matched") == 3


# --- lane D4: get_vulnerabilities_report compaction, get_threads default limit -----------------------------------


def _vuln(i: int) -> dict[str, Any]:
    many = [f"item-{i}-{n}" for n in range(5)]
    return {
        "id": f"GHSA-{i}",
        "summary": "s",
        "details": "d",
        "aliases": many,
        "references": many,
        "fixedVersions": many,
        "severity": "HIGH",
        "dismissed": False,
    }


def _vuln_report(vulnerable: int = 12, clean: int = 3) -> dict[str, Any]:
    deps = [
        {
            "packageName": f"pkg-{i}",
            "version": "1.0",
            "vulnerabilityCount": 7 if i == 0 else 1,
            "vulnerabilities": [_vuln(n) for n in range(7 if i == 0 else 1)],
        }
        for i in range(vulnerable)
    ]
    deps += [
        {"packageName": f"clean-{i}", "version": "1.0", "vulnerabilityCount": 0, "vulnerabilities": []}
        for i in range(clean)
    ]
    return {"scan": {"status": "SCANNED", "message": "Scan completed against OSV.dev."}, "dependencies": deps}


class _FakeVulnService:
    scan_notice = ""

    def __init__(self, report: dict[str, Any]) -> None:
        self.cached = report

    def report(self) -> dict[str, Any]:
        return self.cached


def _call_or_error(ctx: SharpitContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return call_tool(_call(ctx), name, args, via="mcp")
    except RpcError as exc:
        return {"rpcError": exc.message}


def test_mcp_vulnerabilities_compacts_dependencies_and_advisories(monkeypatch: pytest.MonkeyPatch):
    # ported: McpAgentViewsTests.vulnerabilitiesCompactsDependenciesAndAdvisories
    from sharpit.engine import tools

    cached = _vuln_report()
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {})
    names = [d["packageName"] for d in out.get("dependencies", [])]
    assert names == [f"pkg-{i}" for i in range(10)], "default limit 10, vulnerable dependencies only"
    assert out.get("page", {}).get("hasMore") is True
    first = out["dependencies"][0]
    assert len(first["vulnerabilities"]) == 5, "ADVISORIES_PER_DEPENDENCY = 5"
    assert first.get("advisories") == {"total": 7, "returned": 5, "truncated": True}
    advisory = first["vulnerabilities"][0]
    assert [len(advisory[k]) for k in ("aliases", "references", "fixedVersions")] == [3, 3, 3]
    assert len(cached["dependencies"][0]["vulnerabilities"]) == 7, "the cached report is never mutated"
    assert len(cached["dependencies"][0]["vulnerabilities"][0]["aliases"]) == 5


def test_mcp_vulnerabilities_query_includes_clean_dependencies(monkeypatch: pytest.MonkeyPatch):
    # ported: McpAgentViewsTests.vulnerabilitiesQueryMatchesAnyDependency
    from sharpit.engine import tools

    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(_vuln_report()))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "clean-1", "limit": 3})
    assert [d["packageName"] for d in out.get("dependencies", [])] == ["clean-1"]


# new: licence evidence fields are queryable in the compact dependency report
def test_mcp_vulnerabilities_query_matches_license_value_spdx_and_category(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    report = _vuln_report(vulnerable=0, clean=1)
    report["dependencies"][0]["license"] = {
        "entries": [
            {
                "value": "GNU General Public License",
                "spdxId": "GPL-3.0-only",
                "category": "STRONG_COPYLEFT",
                "source": "License",
            }
        ],
        "incomplete": False,
    }
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(report))

    by_value = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "General Public License"})
    by_spdx = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "GPL-3.0-only"})
    by_category = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "strong copyleft"})
    by_cli = call_tool(_call(_ctx()), "get_vulnerabilities_report", {"query": "GPL-3.0-only"}, via="cli")

    assert [dep["packageName"] for dep in by_value["dependencies"]] == ["clean-0"]
    assert [dep["packageName"] for dep in by_spdx["dependencies"]] == ["clean-0"]
    assert [dep["packageName"] for dep in by_category["dependencies"]] == ["clean-0"]
    assert [dep["packageName"] for dep in by_cli["dependencies"]] == ["clean-0"]


def test_mcp_vulnerabilities_whitespace_query_behaves_as_no_query(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(_vuln_report()))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "  "})
    names = [d["packageName"] for d in out.get("dependencies", [])]
    assert all(not name.startswith("clean-") for name in names)


def test_get_threads_default_limit_is_25(monkeypatch: pytest.MonkeyPatch):
    # ported: McpAgentViews.INVENTORY_DEFAULT_LIMIT (get_threads without a limit returns 25 entries)
    from sharpit.engine import tools

    seen: list[int | None] = []

    def fake(_ctx: SharpitContext, _q: str | None, _s: str | None, _o: int | None, limit: int | None) -> dict[str, Any]:
        seen.append(limit)
        return {}

    monkeypatch.setattr(tools, "threads_report", fake)
    ctx = _ctx(mcp_max_results=200, cli_max_results=10)
    call_tool(_call(ctx), "get_threads", {}, via="mcp")
    call_tool(_call(ctx), "get_threads", {"limit": 50}, via="mcp")
    call_tool(_call(ctx), "get_threads", {}, via="cli")
    assert seen == [25, 50, 10], "absent limit: 25, capped by the via's max results; an explicit limit is kept"


_MISSING_FIELD = object()


def _candidate_report() -> tuple[dict[str, Any], list[str]]:
    ids = [f"CANDIDATE-{i}-" + ("x" * 220) for i in range(100)]
    risky = [
        {
            "groupId": "pypi",
            "artifactId": f"risky-{i}",
            "packageName": f"risky-{i}",
            "version": "1.0",
            "vulnerabilityCount": 1,
            "highestSeverity": "HIGH",
            "vulnerabilities": [_vuln(i)],
            "assessment": {
                "queryComplete": True,
                "detailAssessmentComplete": True,
                "unassessedAdvisoryIds": [],
                "unassessedAdvisoryCount": 0,
            },
        }
        for i in range(10)
    ]
    candidate = {
        "groupId": "pypi",
        "artifactId": "candidate",
        "packageName": "candidate",
        "version": "1.0",
        "vulnerabilityCount": 0,
        "highestSeverity": "NONE",
        "vulnerabilities": [],
        "assessment": {
            "queryComplete": True,
            "detailAssessmentComplete": False,
            "unassessedAdvisoryIds": list(ids),
            "unassessedAdvisoryCount": 105,
        },
    }
    other = {
        "groupId": "pypi",
        "artifactId": "other",
        "packageName": "other",
        "version": "1.0",
        "vulnerabilityCount": 0,
        "highestSeverity": "NONE",
        "vulnerabilities": [],
        "assessment": {
            "queryComplete": True,
            "detailAssessmentComplete": False,
            "unassessedAdvisoryIds": ["OTHER"],
            "unassessedAdvisoryCount": 2,
        },
    }
    return {
        "scanningEnabled": True,
        "total": 12,
        "vulnerable": 10,
        "scan": {"status": "PARTIAL", "message": "Scan completed against OSV.dev."},
        "dependencies": [*risky, candidate, other],
    }, ids


# ported: McpAgentViewsTests.queryOnlyCandidatesRemainSearchableAheadOfDependenciesWithNoFindings
def test_mcp_query_only_candidates_remain_searchable_ahead_of_clean_dependencies(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    report = {
        "scanningEnabled": True,
        "total": 3,
        "vulnerable": 1,
        "scan": {"status": "PARTIAL", "message": "Details unavailable."},
        "dependencies": [
            {
                "packageName": "safe",
                "version": "1.0",
                "vulnerabilityCount": 0,
                "highestSeverity": "NONE",
                "vulnerabilities": [],
                "assessment": {
                    "queryComplete": True,
                    "detailAssessmentComplete": True,
                    "unassessedAdvisoryIds": [],
                    "unassessedAdvisoryCount": 0,
                },
            },
            {
                "packageName": "candidate",
                "version": "1.0",
                "vulnerabilityCount": 0,
                "highestSeverity": "NONE",
                "vulnerabilities": [],
                "assessment": {
                    "queryComplete": True,
                    "detailAssessmentComplete": False,
                    "unassessedAdvisoryIds": ["UNFETCHED-ID"],
                    "unassessedAdvisoryCount": 1,
                },
            },
            {
                "packageName": "risky",
                "version": "1.0",
                "vulnerabilityCount": 1,
                "highestSeverity": "HIGH",
                "vulnerabilities": [_vuln(1)],
                "assessment": {
                    "queryComplete": True,
                    "detailAssessmentComplete": True,
                    "unassessedAdvisoryIds": [],
                    "unassessedAdvisoryCount": 0,
                },
            },
        ],
    }
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(report))

    top = _call_or_error(_ctx(), "get_vulnerabilities_report", {"limit": 2})
    assert [d["packageName"] for d in top.get("dependencies", [])] == ["risky", "candidate"]

    searched = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "unfetched-id", "limit": 10})
    assert [d["packageName"] for d in searched.get("dependencies", [])] == ["candidate"]
    assert searched.get("vulnerable") == 1

    matching_all = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "1.0", "limit": 2})
    assert [d["packageName"] for d in matching_all.get("dependencies", [])] == ["risky", "candidate"]


# ported: McpAgentViewsTests.candidateTotalsSurvivePagingAndSearchWhileOnlyTheProjectedIdPreviewIsShortened
def test_mcp_candidate_totals_survive_paging_and_search_while_preview_is_shortened(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    cached, ids = _candidate_report()
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))

    first_page = _call_or_error(_ctx(), "get_vulnerabilities_report", {"limit": 10})
    advisories = first_page.get("advisories", _MISSING_FIELD)
    assert isinstance(advisories, dict)
    assert list(advisories) == [
        "listed",
        "omitted",
        "detailsOmitted",
        "perDependency",
        "unassessedCandidates",
        "candidateIdsListed",
        "candidateIdsOmitted",
        "hint",
    ]
    assert advisories.get("unassessedCandidates") == 107
    assert advisories.get("candidateIdsListed") == 0
    assert advisories.get("candidateIdsOmitted") == 0

    searched = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "CANDIDATE-99-", "limit": 1})
    projected = searched["dependencies"][0]
    projected_ids = projected["assessment"]["unassessedAdvisoryIds"]
    assert len(projected_ids) == 2
    assert projected_ids[0] == ids[99]
    assert projected["assessment"]["unassessedAdvisoryCount"] == 105
    assert projected["vulnerabilities"] == []
    searched_adv = searched.get("advisories", _MISSING_FIELD)
    assert isinstance(searched_adv, dict)
    assert searched_adv.get("unassessedCandidates") == 107
    assert searched_adv.get("candidateIdsListed") == 2
    assert searched_adv.get("candidateIdsOmitted") == 103

    named = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "candidate", "limit": 1})
    assert len(named["dependencies"][0]["assessment"]["unassessedAdvisoryIds"]) == 2
    assert named.get("advisories", {}).get("candidateIdsOmitted") == 103
    assert len(cached["dependencies"][10]["assessment"]["unassessedAdvisoryIds"]) == 100


def test_mcp_vulnerabilities_advisories_hint_is_null_when_nothing_is_omitted(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    report = {
        "scan": {"status": "SCANNED", "message": "Scan completed against OSV.dev."},
        "dependencies": [
            {"packageName": "pkg-1", "version": "1.0", "vulnerabilityCount": 1, "vulnerabilities": [_vuln(1)]},
            {"packageName": "clean-0", "version": "1.0", "vulnerabilityCount": 0, "vulnerabilities": []},
        ],
    }
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(report))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {})
    advisories = out.get("advisories", _MISSING_FIELD)
    assert isinstance(advisories, dict)
    assert advisories.get("listed") == 1
    assert advisories.get("omitted") == 0
    assert advisories.get("unassessedCandidates") == 0
    assert advisories.get("hint", _MISSING_FIELD) is None


def test_mcp_vulnerabilities_masks_candidate_ids(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    secret = "hunter2candidateSecret"
    cached = {
        "scan": {"status": "PARTIAL", "message": "Details unavailable."},
        "dependencies": [
            {
                "packageName": "widget",
                "version": "1.0",
                "vulnerabilityCount": 0,
                "highestSeverity": "NONE",
                "vulnerabilities": [],
                "assessment": {
                    "queryComplete": True,
                    "detailAssessmentComplete": False,
                    "unassessedAdvisoryIds": [f"password={secret}"],
                    "unassessedAdvisoryCount": 1,
                },
            }
        ],
    }
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {})
    deps = out.get("dependencies", [])
    assert len(deps) == 1
    projected_ids = deps[0]["assessment"]["unassessedAdvisoryIds"]
    assert projected_ids != [f"password={secret}"]
    assert secret not in projected_ids[0]
    assert cached["dependencies"][0]["assessment"]["unassessedAdvisoryIds"] == [f"password={secret}"]


_EXPECTED_VULNERABILITIES_HINT = (
    "Each listed dependency keeps at most 5 advisories with masked details (detailsOmitted is 0) "
    "and at most 3 aliases, references, and fixedVersions; listed and omitted include dismissed advisories. "
    "Without query, clean dependencies are omitted; a query matches packageName, version, advisory IDs, "
    "aliases, and unassessedAdvisoryIds (case-insensitive substring) across all dependencies without lifting "
    "the 5-advisory cap. unassessedCandidates counts candidate associations across the full report before "
    "filtering or paging, not findings. candidateIdsListed and candidateIdsOmitted describe the listed "
    "dependencies; each keeps at most 2 candidate IDs, query matches first (dropped under METADATA_ONLY "
    "exposure). Query a candidate ID to bring it into the preview."
)


def test_mcp_vulnerabilities_advisories_hint_is_exact(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    cached, _ids = _candidate_report()
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {"limit": 10})
    advisories = out.get("advisories", _MISSING_FIELD)
    assert isinstance(advisories, dict)
    assert advisories.get("hint", _MISSING_FIELD) == _EXPECTED_VULNERABILITIES_HINT


def test_mcp_vulnerabilities_exact_package_query_keeps_five_advisories_with_details(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    cached = _vuln_report(vulnerable=1, clean=1)
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))
    out = _call_or_error(_ctx(), "get_vulnerabilities_report", {"query": "pkg-0", "limit": 10})
    deps = out.get("dependencies", [])
    assert len(deps) == 1
    vulns = deps[0].get("vulnerabilities", [])
    assert len(vulns) == 5
    assert vulns[0].get("details", _MISSING_FIELD) == "d"
    advisories = out.get("advisories", _MISSING_FIELD)
    assert isinstance(advisories, dict)
    assert advisories.get("listed", _MISSING_FIELD) == 5
    assert advisories.get("omitted", _MISSING_FIELD) == 2
    assert advisories.get("detailsOmitted", _MISSING_FIELD) == 0
    assert advisories.get("hint", _MISSING_FIELD) == _EXPECTED_VULNERABILITIES_HINT


def test_mcp_vulnerabilities_metadata_only_drops_candidate_ids_keeping_count(monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import tools

    cached, _ids = _candidate_report()
    monkeypatch.setattr(tools, "vulnerability_service", lambda _ctx: _FakeVulnService(cached))
    out = _call_or_error(
        _ctx(expose_values="METADATA_ONLY"), "get_vulnerabilities_report", {"query": "candidate", "limit": 1}
    )
    deps = out.get("dependencies", [])
    assert len(deps) == 1
    assessment = deps[0].get("assessment", {})
    assert assessment.get("unassessedAdvisoryIds", _MISSING_FIELD) == []
    assert assessment.get("unassessedAdvisoryCount", _MISSING_FIELD) == 105
    advisories = out.get("advisories", _MISSING_FIELD)
    assert isinstance(advisories, dict)
    assert advisories.get("unassessedCandidates", _MISSING_FIELD) == 107
    assert advisories.get("candidateIdsListed", _MISSING_FIELD) == 0
    assert advisories.get("candidateIdsOmitted", _MISSING_FIELD) == 105


def _activity_ctx(monkeypatch: pytest.MonkeyPatch) -> SharpitContext:
    import time

    from sharpit.engine import sqla
    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.capture.exchanges import HttpExchangeBuffer, exchange_row
    from sharpit.engine.capture.sqltrace import SqlTraceRecorder

    monkeypatch.setattr(sqla, "unavailable_reason", lambda: None)
    ctx = _ctx(activity_request_slow_threshold_ms=500)
    ctx.capture.exchanges = HttpExchangeBuffer(200)
    ctx.capture.exceptions = ExceptionStore(100, 25, 50, ctx.masker, application=lambda: None)
    ctx.capture.sql_trace = SqlTraceRecorder(ctx.masker, slow_query_threshold_millis=100)

    now = time.time_ns()

    def add_req(rid: str, method: str, path: str, route: str, duration_ms: int, status: int = 200) -> None:
        assert ctx.capture.exchanges is not None
        ctx.capture.exchanges.add(
            exchange_row(
                ctx.masker,
                request_id=rid,
                started_epoch_ns=now,
                method=method,
                path=path,
                query_string=b"",
                status=status,
                duration_ms=duration_ms,
                size=0,
                client=None,
                user=None,
                request_headers=[],
                response_headers=[],
                finished_epoch_ns=now + duration_ms * 1_000_000,
                route=route,
            )
        )

    def add_sql(rid: str | None, sql: str, duration_ms: int) -> None:
        assert ctx.capture.sql_trace is not None
        ctx.capture.sql_trace.record(
            sql,
            request_id=rid,
            duration_ns=duration_ms * 1_000_000,
            thread="t",
            connection_id=None,
            dialect=Dialect.POSTGRESQL,
        )

    def add_exc(rid: str | None, path: str, exc_cls: type[Exception] = ValueError) -> None:
        assert ctx.capture.exceptions is not None
        info = RequestInfo(rid, "c", "GET", path, "app:x", 0, None) if rid else None
        try:
            raise exc_cls(f"boom-{path}")
        except exc_cls as exc:
            ctx.capture.exceptions.record(exc, "request", info, "t")

    add_req("r-x", "GET", "/x/7", "/x/{id}", duration_ms=10)
    add_sql("r-x", "select * from orders where id = 1", duration_ms=150)
    add_sql("r-x", "select * from orders where id = 2", duration_ms=5)
    add_exc("r-x", "/x/7", ValueError)

    add_req("r-y", "GET", "/y", "/y", duration_ms=750)
    add_sql("r-y", "select * from pets where id = 1", duration_ms=200)
    add_exc("r-y", "/y", RuntimeError)

    add_sql(None, "select * from orphan_orders", duration_ms=10)
    add_exc(None, "/orphan", KeyError)
    return ctx


def test_get_live_activity_selects_type_severity_and_text_qualifiers(monkeypatch: pytest.MonkeyPatch):
    ctx = _activity_ctx(monkeypatch)

    sql_only = _call_or_error(ctx, "get_live_activity", {"query": "SQL"})
    assert {e["type"] for e in sql_only["entries"]} == {"SQL"}
    assert len(sql_only["entries"]) == 4

    slow_only = _call_or_error(ctx, "get_live_activity", {"query": "slow"})
    assert {e["severity"] for e in slow_only["entries"]} == {"SLOW"}
    assert {(e["type"], e["parentId"] or e["id"]) for e in slow_only["entries"]} == {
        ("REQUEST", "r-y"),
        ("SQL", "r-x"),
        ("SQL", "r-y"),
    }

    combined = _call_or_error(ctx, "get_live_activity", {"query": "SQL slow orders"})
    assert len(combined["entries"]) == 1
    entry = combined["entries"][0]
    assert (entry["type"], entry["severity"]) == ("SQL", "SLOW")
    assert "orders" in entry["summary"].lower()


def test_get_live_activity_route_and_run_qualifiers_on_the_buffer_fallback_warn_and_keep_every_entry(
    monkeypatch: pytest.MonkeyPatch,
):
    # no BootUI test; covers LiveActivityController.java:937-948 through BootUiMcpTools.java:343-356: without a journal
    # the buffers serve the feed and the route and run qualifiers are named in a warning, not applied
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    ctx = _activity_ctx(monkeypatch)
    assert ctx.capture.journal is None
    everything = _call_or_error(ctx, "get_live_activity", {})
    assert len(everything["entries"]) == 9
    for query in ("route:/x/{id}", f"run:{ctx.run_id}", "run:other-run"):
        out = _call_or_error(ctx, "get_live_activity", {"query": query})
        assert out["entries"] == everything["entries"], query
        assert BUFFER_SOURCE_FILTERS in out["warnings"], query


def test_get_live_activity_durable_scope_qualifiers(monkeypatch: pytest.MonkeyPatch):
    ctx = _activity_ctx(monkeypatch)
    for qualifier in ("namespace:prod", "application:shop", f"instance:{ctx.instance_id}", "instance:host-a"):
        scoped = _call_or_error(ctx, "get_live_activity", {"query": qualifier})
        assert scoped["entries"] == []
        assert any("durable" in w.lower() and "not available" in w.lower() for w in scoped["warnings"])


def test_get_live_activity_with_qualifiers_has_no_side_effects(
    monkeypatch: pytest.MonkeyPatch, no_side_effects: SideEffectGuard
):
    ctx = _activity_ctx(monkeypatch)
    no_side_effects.block_network()
    sql_slow = _call_or_error(ctx, "get_live_activity", {"query": "SQL slow orders"})
    by_route = _call_or_error(ctx, "get_live_activity", {"query": "route:/x/{id}"})
    by_run = _call_or_error(ctx, "get_live_activity", {"query": f"run:{ctx.run_id}"})
    durable = _call_or_error(ctx, "get_live_activity", {"query": "namespace:prod"})
    assert len(sql_slow["entries"]) == 1
    assert len(by_route["entries"]) == 9
    assert len(by_run["entries"]) == 9
    assert durable["entries"] == []
    assert no_side_effects.violations == []


# --- get_live_activity over the journal feed (Task 21; S24, S24b) -----------------------------------------------------


def _journal_activity_ctx(monkeypatch: pytest.MonkeyPatch) -> SharpitContext:
    """A context whose journal records two requests on two routes, one with a child statement, and whose exchange
    buffer holds one request; get_live_activity serves the journal by default (D-source), as MCP and CLI carry no
    source argument."""
    import time

    from sharpit.engine.capture.exchanges import HttpExchangeBuffer, exchange_row
    from sharpit.engine.capture.journal import RuntimeJournal

    ctx = _ctx()
    journal = ctx.capture.journal = RuntimeJournal(masker=ctx.masker, run_id=ctx.run_id)
    now = int(time.time() * 1000)
    for rid, path, template, ago in (("r-x", "/x/7", "/x/{id}", 30), ("r-y", "/y", "/y", 20)):
        assert journal.offer(
            {
                "source": "http",
                "method": "GET",
                "path": path,
                "routeTemplate": template,
                "status": 200,
                "durationNanos": 1_000_000,
                "epochMillis": now - ago,
                "requestId": rid,
                "thread": "t",
            }
        )
    assert journal.offer(
        {
            "source": "sql",
            "sql": "select * from orders where id = 1",
            "durationNanos": 500_000,
            "startedAt": now - 25,
            "requestId": "r-x",
            "thread": "t",
        }
    )
    buffer = ctx.capture.exchanges = HttpExchangeBuffer(200)
    started = (now - 10) * 1_000_000
    buffer.add(
        exchange_row(
            ctx.masker, request_id="b-1", started_epoch_ns=started, method="GET", path="/b", query_string=b"",
            status=200, duration_ms=1, size=0, client=None, user=None, request_headers=[], response_headers=[],
            finished_epoch_ns=started + 1_000_000, route="/b",
        )
    )  # fmt: skip
    return ctx


def _journal_rest(ctx: SharpitContext, **filters: Any) -> list[dict[str, Any]]:
    from sharpit.engine.capture.activity import activity_report

    return activity_report(ctx, None, None, None, None, None, source="journal", **filters)["entries"]


@pytest.mark.parametrize("via", ["mcp", "cli"])
def test_get_live_activity_reads_the_journal_over_mcp_and_cli(monkeypatch: pytest.MonkeyPatch, via: str):
    # no BootUI test; S24: McpAgentViews.liveActivity (McpAgentViews.java:227-330) over the journal feed
    ctx = _journal_activity_ctx(monkeypatch)

    def tool(args: dict[str, Any]) -> dict[str, Any]:
        return call_tool(_call(ctx), "get_live_activity", args, via=via)  # pyright: ignore[reportArgumentType]

    everything = tool({})
    assert everything["sources"] == ["Runtime journal"]
    assert everything["entries"] == _journal_rest(ctx)
    by_route = tool({"query": "route:/x/{id}"})["entries"]
    assert by_route == _journal_rest(ctx, route="/x/{id}")
    assert {(e["type"], e["parentId"] or e["id"]) for e in by_route} == {("REQUEST", "r-x"), ("SQL", "r-x")}
    assert tool({"query": f"run:{ctx.run_id}"})["entries"] == _journal_rest(ctx)
    assert tool({"query": "run:other-run"})["entries"] == []


def test_get_live_activity_text_query_names_its_window(monkeypatch: pytest.MonkeyPatch):
    # no BootUI test; covers McpAgentViews.java:285-293 (D-q, D-window) over the journal feed
    from sharpit.engine.capture import activity_feed

    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 2)
    monkeypatch.setattr(activity_feed, "TEXT_WINDOW_EVENTS", 2)
    ctx = _journal_activity_ctx(monkeypatch)
    out = _call_or_error(ctx, "get_live_activity", {"query": "orders"})
    window = activity_feed.WINDOW_WARNING.format(searched=2, retained=3)
    assert [w for w in out["warnings"] if w.startswith("Searched the newest")] == [window]


@pytest.mark.parametrize("via", ["mcp", "cli"])
@pytest.mark.parametrize("qualifier", ["namespace", "application", "instance"])
def test_characterization_durable_qualifiers_empty_the_feed_and_warn_over_mcp_and_cli(
    monkeypatch: pytest.MonkeyPatch, qualifier: str, via: str
):
    # no BootUI test; S24b: durable qualifiers refused on the live feed (McpAgentViews.java:227-330)
    from sharpit.engine.capture.activity import DURABLE_HISTORY_UNAVAILABLE

    ctx = _journal_activity_ctx(monkeypatch)

    def tool(args: dict[str, Any]) -> dict[str, Any]:
        return call_tool(_call(ctx), "get_live_activity", args, via=via)  # pyright: ignore[reportArgumentType]

    assert tool({})["entries"], "positive control: without a qualifier the feed returns rows"
    scoped = tool({"query": f"{qualifier}:prod"})
    assert scoped["entries"] == []
    assert DURABLE_HISTORY_UNAVAILABLE in scoped["warnings"]


def test_characterization_get_live_activity_on_the_journal_has_no_side_effects(
    monkeypatch: pytest.MonkeyPatch, no_side_effects: SideEffectGuard
):
    ctx = _journal_activity_ctx(monkeypatch)
    everything = _call_or_error(ctx, "get_live_activity", {})
    for query in ("route:/x/{id}", f"run:{ctx.run_id}", "orders", "namespace:prod"):
        _call_or_error(ctx, "get_live_activity", {"query": query})
    assert everything["sources"] == ["Runtime journal"]
    assert everything["entries"], "positive control: the journal rows were read"
    assert no_side_effects.violations == []
