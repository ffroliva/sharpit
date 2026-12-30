import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.tools import COMMANDS, TOOLS

ROOT = Path(__file__).parents[1]
FIXTURE_CURRENT = ROOT / "fixtures" / "bootui" / "2.8.0" / "tools.json"
# The gap set compares 2.4.0 with 2.8.0; every 2.5.0 description change is in DESCRIPTION_MATCHED.
FIXTURE_PREVIOUS = ROOT / "fixtures" / "bootui" / "2.4.0" / "tools.json"
FIXTURE_OLD = ROOT / "fixtures" / "bootui" / "2.3.0" / "tools.json"
BOOTUI_TOOLS = json.loads(FIXTURE_CURRENT.read_text("utf-8"))["tools"]
BOOTUI_TOOLS_PREVIOUS = json.loads(FIXTURE_PREVIOUS.read_text("utf-8"))["tools"]
BOOTUI_TOOLS_OLD = json.loads(FIXTURE_OLD.read_text("utf-8"))["tools"]
BOOTUI = {tool["name"]: tool for tool in BOOTUI_TOOLS}
SHARPIT = {tool.name: tool for tool in TOOLS}


def _normalise_schema(schema: dict[str, Any]) -> dict[str, Any]:
    def normalise(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {name: normalise(child, name) for name, child in value.items()}
        if isinstance(value, list):
            return [normalise(child) for child in value]
        if key == "description" and isinstance(value, str):
            return value.replace("bootui.mcp.max-results", "SHARPIT_MCP_MAX_RESULTS")
        return value

    return normalise(schema)


def _client() -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)


MATCHED_TOOLS = (
    "get_architecture_report",
    "architecture_scan",
    "mysql_read",
    "get_mysql_report",
    "oracle_read",
    "get_oracle_report",
    "get_database_connection_pools",
    "get_database_connection_pool_sizing",
    "get_ai_overview",
    "postgresql_read",
    "get_postgresql_report",
    "get_database_advisor_report",
    "database_advisor_scan",
    "get_pentest_report",
    "pentest_scan",
    "clear_exceptions",
    "get_exceptions",
    "get_exception_detail",
    "get_health",
    "get_metrics",
    "get_overview",
    "get_request_profile",
    "get_rest_api_report",
    "rest_api_scan",
    "get_security_report",
    "security_scan",
    "clear_sql_traces",
    "pause_sql_trace_recording",
    "resume_sql_trace_recording",
    "clear_traces",
    "clear_transactions",
    "get_profile_diff",
    "get_transactions",
    "pause_transaction_recording",
    "resume_transaction_recording",
    "vulnerabilities_scan",
    "get_startup_timeline",
    "get_scheduled_tasks",
    "get_runtime_insights",
    "get_runtime_insight",
    "clear_resource_profile_baseline",
    "pin_resource_profile_baseline",
    "start_resource_profile",
    "get_resource_profile",
    "stop_resource_profile",
)
PARTIAL_TOOLS = (
    "get_live_activity",
    "get_architecture_rule_violations",
    "get_beans",
    "get_config",
    "get_database_advisor_rule_violations",
    "get_http_exchanges",
    "get_http_routes",
    "get_loggers",
    "get_log_tail",
    "get_mappings",
    "get_rest_api_rule_violations",
    "get_security_logs",
    "get_security_rule_violations",
    "get_sql_traces",
    "get_threads",
    "get_traces",
    "get_vulnerabilities_report",
)
MISSING_TOOLS = (
    "get_cache_stats",
    "get_code_inventory",
    "get_code_paths",
    "get_conditions",
    "get_crac_report",
    "crac_scan",
    "get_flyway_migrations",
    "get_liquibase_changesets",
    "get_dev_services",
    "get_devtools_status",
    "get_fault_tolerance",
    "get_graalvm_report",
    "graalvm_scan",
    "get_hibernate_report",
    "hibernate_scan",
    "get_hibernate_statistics",
    "get_hibernate_rule_violations",
    "get_http_sessions",
    "get_runtime_run_comparison",
    "get_runtime_impact",
    "get_jms_activity",
    "get_jvm_tuning",
    "get_kafka_activity",
    "disable_low_footprint",
    "enable_low_footprint",
    "get_low_footprint",
    "get_emails",
    "analyze_heap_dump",
    "get_heap_dump_report",
    "get_live_memory",
    "get_memory_report",
    "memory_scan",
    "get_memory_rule_violations",
    "get_method_probe",
    "start_method_probe",
    "get_rabbitmq_activity",
    "get_spring_data_repositories",
    "clear_rest_client_traces",
    "pause_rest_client_recording",
    "resume_rest_client_recording",
    "get_rest_client_traces",
    "get_spring_security",
    "get_spring_report",
    "spring_scan",
    "get_spring_rule_violations",
    "cancel_thread_observation",
    "capture_thread_snapshot",
    "clear_thread_snapshots",
    "get_thread_snapshots",
    "get_thread_observation",
    "start_thread_observation",
    "get_thread_analysis",
    "get_thread_detail",
    "get_websockets",
    # BootUI 2.8.0 additions, not yet ported or not applicable; each lane that ports one moves it out of this tuple.
    "clear_code_paths_baseline",
    "pin_code_paths_baseline",
    "compare_code_paths",
    "get_jvm_tuning_advisor",
    "get_startup_check",
    "pentest_abort",
    "pentest_bola_scan",
    "get_pentest_findings",
    "get_pentest_personas",
    "pentest_probe",
    "pentest_retest",
    "get_pentest_status",
    "get_pentest_surface",
    "clear_pentest_targets",
    "start_pentest_targets",
    "get_pentest_targets",
    "stop_pentest_targets",
)
# W6 floor (DEFAULT TAKEN 2): registered with BootUI's schema, action flag and panel, but the matrix row stays partial
# because sharpit has no agent sensors yet, so they carry no bootui mark
FLOOR_TOOLS = ("get_agent_status", "enable_agent_sensor", "disable_agent_sensor", "get_side_effects")
SHARPIT_ONLY = (
    "fastapi_scan",
    "get_data_repositories",
    "get_sqlalchemy_statistics",
    "enable_sqlalchemy_statistics",
    "get_alembic_migrations",
    "get_sql_trace_insights",
    "get_fastapi_rule_violations",
    "get_fastapi_report",
    "get_fastapi_security",
)
MATCHED_CLI = tuple((BOOTUI[name]["command"], name) for name in MATCHED_TOOLS)

pytestmark = [
    pytest.mark.bootui("cli:ai overview"),
    pytest.mark.bootui("cli:architecture report"),
    pytest.mark.bootui("cli:architecture scan"),
    pytest.mark.bootui("cli:db mysql read"),
    pytest.mark.bootui("cli:db mysql report"),
    pytest.mark.bootui("cli:db oracle read"),
    pytest.mark.bootui("cli:db oracle report"),
    pytest.mark.bootui("cli:db pool-sizing"),
    pytest.mark.bootui("cli:db pools"),
    pytest.mark.bootui("cli:db postgres read"),
    pytest.mark.bootui("cli:db postgres report"),
    pytest.mark.bootui("cli:db report"),
    pytest.mark.bootui("cli:db scan"),
    pytest.mark.bootui("cli:exceptions clear"),
    pytest.mark.bootui("cli:exceptions list"),
    pytest.mark.bootui("cli:exceptions show"),
    pytest.mark.bootui("cli:health"),
    pytest.mark.bootui("cli:insights list"),
    pytest.mark.bootui("cli:insights show"),
    pytest.mark.bootui("cli:metrics"),
    pytest.mark.bootui("cli:overview"),
    pytest.mark.bootui("cli:pentest report"),
    pytest.mark.bootui("cli:pentest scan"),
    pytest.mark.bootui("cli:profile diff"),
    pytest.mark.bootui("cli:request-profile"),
    pytest.mark.bootui("cli:resource-profile baseline clear"),
    pytest.mark.bootui("cli:resource-profile baseline pin"),
    pytest.mark.bootui("cli:resource-profile start"),
    pytest.mark.bootui("cli:resource-profile status"),
    pytest.mark.bootui("cli:resource-profile stop"),
    pytest.mark.bootui("cli:rest-api report"),
    pytest.mark.bootui("cli:rest-api scan"),
    pytest.mark.bootui("cli:security report"),
    pytest.mark.bootui("cli:security scan"),
    pytest.mark.bootui("cli:sql clear"),
    pytest.mark.bootui("cli:startup"),
    pytest.mark.bootui("cli:scheduled"),
    pytest.mark.bootui("cli:sql pause"),
    pytest.mark.bootui("cli:sql resume"),
    pytest.mark.bootui("cli:traces clear"),
    pytest.mark.bootui("cli:tx clear"),
    pytest.mark.bootui("cli:tx list"),
    pytest.mark.bootui("cli:tx pause"),
    pytest.mark.bootui("cli:tx resume"),
    pytest.mark.bootui("cli:vulnerabilities scan"),
    pytest.mark.bootui("tool:architecture_scan"),
    pytest.mark.bootui("tool:clear_exceptions"),
    pytest.mark.bootui("tool:clear_resource_profile_baseline"),
    pytest.mark.bootui("tool:clear_sql_traces"),
    pytest.mark.bootui("tool:clear_traces"),
    pytest.mark.bootui("tool:clear_transactions"),
    pytest.mark.bootui("tool:database_advisor_scan"),
    pytest.mark.bootui("tool:get_ai_overview"),
    pytest.mark.bootui("tool:get_architecture_report"),
    pytest.mark.bootui("tool:get_database_advisor_report"),
    pytest.mark.bootui("tool:get_database_connection_pool_sizing"),
    pytest.mark.bootui("tool:get_database_connection_pools"),
    pytest.mark.bootui("tool:get_exception_detail"),
    pytest.mark.bootui("tool:get_exceptions"),
    pytest.mark.bootui("tool:get_health"),
    pytest.mark.bootui("tool:get_metrics"),
    pytest.mark.bootui("tool:get_mysql_report"),
    pytest.mark.bootui("tool:get_oracle_report"),
    pytest.mark.bootui("tool:get_overview"),
    pytest.mark.bootui("tool:get_pentest_report"),
    pytest.mark.bootui("tool:get_postgresql_report"),
    pytest.mark.bootui("tool:get_profile_diff"),
    pytest.mark.bootui("tool:get_request_profile"),
    pytest.mark.bootui("tool:get_resource_profile"),
    pytest.mark.bootui("tool:get_rest_api_report"),
    pytest.mark.bootui("tool:get_runtime_insight"),
    pytest.mark.bootui("tool:get_runtime_insights"),
    pytest.mark.bootui("tool:get_security_report"),
    pytest.mark.bootui("tool:get_startup_timeline"),
    pytest.mark.bootui("tool:get_scheduled_tasks"),
    pytest.mark.bootui("tool:get_transactions"),
    pytest.mark.bootui("tool:mysql_read"),
    pytest.mark.bootui("tool:oracle_read"),
    pytest.mark.bootui("tool:pause_sql_trace_recording"),
    pytest.mark.bootui("tool:pause_transaction_recording"),
    pytest.mark.bootui("tool:pin_resource_profile_baseline"),
    pytest.mark.bootui("tool:postgresql_read"),
    pytest.mark.bootui("tool:pentest_scan"),
    pytest.mark.bootui("tool:rest_api_scan"),
    pytest.mark.bootui("tool:resume_sql_trace_recording"),
    pytest.mark.bootui("tool:resume_transaction_recording"),
    pytest.mark.bootui("tool:security_scan"),
    pytest.mark.bootui("tool:start_resource_profile"),
    pytest.mark.bootui("tool:stop_resource_profile"),
    pytest.mark.bootui("tool:vulnerabilities_scan"),
]


def test_w7_ai_overview_tool_and_command_are_registered() -> None:
    assert "get_ai_overview" in SHARPIT
    assert COMMANDS.get("get_ai_overview") == "ai overview"


def test_bootui_marks_equal_the_matched_rows() -> None:
    source = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    assignment = next(
        (
            node
            for node in source.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets)
        ),
        None,
    )
    marked = {
        call.args[0].value
        for call in ast.walk(assignment.value if assignment is not None else ast.List(elts=[], ctx=ast.Load()))
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "bootui"
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
    }
    assert marked == {"tool:" + name for name in MATCHED_TOOLS} | {"cli:" + command for command, _ in MATCHED_CLI}


@pytest.mark.parametrize("name", MATCHED_TOOLS, ids=lambda name: f"tool:{name}")
def test_tool_catalogue_matches_bootui(name: str) -> None:
    local, oracle = SHARPIT[name], BOOTUI[name]
    assert local.name == oracle["name"]
    assert _normalise_schema(local.input_schema) == _normalise_schema(oracle["inputSchema"])
    assert local.default_limit == oracle.get("defaultLimit")
    assert local.action is oracle["action"]
    assert local.panel == oracle["panel"]


@pytest.mark.parametrize("name", FLOOR_TOOLS, ids=lambda name: f"tool:{name}")
def test_floor_tool_catalogue_matches_bootui(name: str) -> None:
    local, oracle = SHARPIT[name], BOOTUI[name]
    assert _normalise_schema(local.input_schema) == _normalise_schema(oracle["inputSchema"])
    assert local.default_limit == oracle.get("defaultLimit")
    assert local.action is oracle["action"]
    assert local.panel == oracle["panel"]
    assert COMMANDS[name] == oracle["command"]


@pytest.mark.parametrize("name", PARTIAL_TOOLS, ids=lambda name: f"tool:{name}")
def test_partial_tool_catalogue_difference_is_known(name: str) -> None:
    local, oracle = SHARPIT[name], BOOTUI[name]
    assert local.name == oracle["name"]
    assert _normalise_schema(local.input_schema) != _normalise_schema(oracle["inputSchema"])
    assert (local.default_limit == oracle.get("defaultLimit")) is (
        name
        not in {"get_live_activity", "get_beans", "get_config", "get_http_exchanges", "get_log_tail", "get_sql_traces"}
    )
    assert local.action is oracle["action"]
    assert local.panel == oracle["panel"]


def test_tool_coverage_matches_fixture() -> None:
    classified = set(MATCHED_TOOLS) | set(PARTIAL_TOOLS) | set(MISSING_TOOLS) | set(FLOOR_TOOLS)
    assert classified == set(BOOTUI)
    assert len(BOOTUI_TOOLS) == 137
    assert set(SHARPIT) - set(BOOTUI) == set(SHARPIT_ONLY)
    assert set(COMMANDS) - set(BOOTUI) == set(SHARPIT_ONLY)
    cli_paths = {
        (BOOTUI[name]["command"], name) for name in (*MATCHED_TOOLS, *PARTIAL_TOOLS, *MISSING_TOOLS, *FLOOR_TOOLS)
    }
    assert cli_paths == {(tool["command"], tool["name"]) for tool in BOOTUI_TOOLS}
    assert len(cli_paths) == 137
    assert {(COMMANDS[name], name) for name in SHARPIT_ONLY} == {
        (command, name) for name, command in COMMANDS.items() if name not in BOOTUI
    }


@pytest.mark.parametrize(("command", "name"), MATCHED_CLI, ids=lambda value: str(value))
def test_cli_path_maps_to_bootui_tool(command: str, name: str) -> None:
    response = _client().get("/sharpit/api/cli").json()
    tools = {tool["name"]: tool for tool in response["tools"]}
    local = tools[name]
    oracle = BOOTUI[name]
    assert local["name"] == oracle["name"]
    assert oracle["command"] == command
    assert local["command"] == command
    assert local["action"] is oracle["action"]
    assert local["panel"] == oracle["panel"]


def test_cli_default_limit_matches_bootui() -> None:
    # CliServerStatus exposes the effective CLI result limit, not each tool's input defaultLimit.
    assert _client().get("/sharpit/api/cli").json()["maxResults"] == 200


# Tool descriptions: sharpit words most descriptions for Python, so only these tools carry BootUI's text byte for byte.
DESCRIPTION_MATCHED = (
    "disable_low_footprint",
    "get_loggers",
    "get_low_footprint",
    "get_mappings",
    "get_metrics",
    "get_oracle_report",
    "get_postgresql_report",
    "pentest_scan",
    "get_profile_diff",
    "get_request_profile",
)
_TOOL_STATUS = json.loads(Path(__file__).with_name("tools_status.json").read_text(encoding="utf-8"))
DESCRIPTION_GAPS_28 = {row["name"] for row in _TOOL_STATUS["tools"] if row["status"] != "matched"}
# Tools whose 2.4.0 description changes sharpit adopted.
DESCRIPTION_ADOPTED_24: tuple[str, ...] = (
    "get_exceptions",
    "get_runtime_insight",
    "get_runtime_insights",
)
MATCHED_TOOLS_PIN = 45  # a lane that moves a tool into MATCHED_TOOLS raises this in the same commit


@pytest.mark.parametrize("name", DESCRIPTION_MATCHED)
def test_description_equals_bootui(name: str) -> None:
    assert SHARPIT[name].description == BOOTUI[name]["description"]


def test_the_oracle_read_differs_from_bootui_only_in_what_it_reads() -> None:
    adapted = BOOTUI["oracle_read"]["description"].replace("JDBC datasources", "SQLAlchemy engines")
    assert SHARPIT["oracle_read"].description == adapted


def test_description_matched_is_complete() -> None:
    byte_equal = {
        name for name, tool in SHARPIT.items() if name in BOOTUI and tool.description == BOOTUI[name]["description"]
    }
    assert set(DESCRIPTION_MATCHED) == byte_equal


def test_description_gaps_are_recorded_for_bootui_2_8_0() -> None:
    previous = {tool["name"]: tool for tool in BOOTUI_TOOLS_PREVIOUS}
    changed = {
        name
        for name, tool in BOOTUI.items()
        if name not in previous
        or (tool["description"], tool.get("summary")) != (previous[name]["description"], previous[name].get("summary"))
    }
    assert set(DESCRIPTION_GAPS_28) == changed - set(DESCRIPTION_MATCHED)
    assert all(row["status"] in {"matched", "partial", "missing"} for row in _TOOL_STATUS["tools"])


def test_tool_status_records_the_current_fixture_and_reasons() -> None:
    assert _TOOL_STATUS["fixture"] == FIXTURE_CURRENT.relative_to(ROOT.parent).as_posix()
    assert all(row["reason"].strip() for row in _TOOL_STATUS["tools"] if row["status"] != "matched")


def test_advisor_descriptions_match_sharpit_capabilities():
    # Query guidance names only behavior implemented by sharpit; WebSocket coverage remains explicitly incomplete.
    rest_api = SHARPIT["get_rest_api_report"].description
    rest_api_scan = SHARPIT["rest_api_scan"].description
    security = SHARPIT["get_security_report"].description
    security_scan = SHARPIT["security_scan"].description
    dependencies = SHARPIT["get_vulnerabilities_report"].description
    dependency_scan = SHARPIT["vulnerabilities_scan"].description
    query_help = SHARPIT["get_vulnerabilities_report"].input_schema["properties"]["query"]["description"]

    assert "exposure inventory" in rest_api
    assert "exposure inventory" in rest_api_scan
    assert "FastAPI middleware and security configuration" in security
    assert "FastAPI middleware and security configuration" in security_scan
    assert "local analyzer declarations" not in security
    assert "WebSocket origin policy coverage is incomplete" in security
    assert "WebSocket origin policy coverage is incomplete" in security_scan
    assert "CycloneDX VEX" in dependencies
    assert "Local licence evidence" in dependencies
    assert "licence values, SPDX identifiers, and licence categories" in query_help
    assert "Dependencies advisor" in dependency_scan
    assert "Vulnerabilities advisor" not in dependencies


def test_matched_tools_ratchet() -> None:
    """Pinned count a lane raises when it closes a row; lowering a pin needs its reason in the PR body."""
    assert len(MATCHED_TOOLS) == MATCHED_TOOLS_PIN


def _added_sentences(name: str) -> list[str]:
    previous = next(t for t in BOOTUI_TOOLS_OLD if t["name"] == name)["description"]
    current = BOOTUI[name]["description"]

    def sentences(text: str) -> list[str]:
        return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]

    prev_set = set(sentences(previous))
    return [s for s in sentences(current) if s not in prev_set]


# Pinned sentence checks for adopted tools where exact BootUI wording cannot be taken verbatim
# (e.g. tool relies on Java agent sensors or CLI-only semantics that sharpit adapts).
ADOPTED_PINNED_CHECKS: dict[str, tuple[str, ...]] = {
    "get_exceptions": (
        "Without a caught-exceptions sensor, caughtInCode is null; "
        "insufficient and partial are evidence states, not findings.",
        "totalExceptions counts the occurrences in the retained groups, "
        "reset via CLI exceptions clear (clear_exceptions is refused over MCP).",
    ),
}


# ported: McpToolDescriptionsTests.runtimeAndCaughtExceptionDescriptionsNameIncompleteEvidenceStates (BootUI 2.4.0)
@pytest.mark.parametrize("name", DESCRIPTION_ADOPTED_24)
def test_adopted_tool_descriptions_contain_2_4_0_changes(name: str) -> None:
    description = SHARPIT[name].description
    if name in ADOPTED_PINNED_CHECKS:
        for pinned_sentence in ADOPTED_PINNED_CHECKS[name]:
            assert pinned_sentence in description
    else:
        for sentence in _added_sentences(name):
            adapted = sentence.replace("BootUI", "sharpit").replace("bootui", "sharpit")
            assert adapted in description


def test_the_pool_sizing_text_states_what_sharpit_cannot_tell() -> None:
    assert "get_database_connection_pool_sizing" in SHARPIT
    text = SHARPIT["get_database_connection_pool_sizing"].description
    assert "`INSUFFICIENT_EVIDENCE`, `NO_RESIZE_NEEDED` or `SHORTEN_HOLD_TIME_FIRST`" in text
    assert "sharpit proposes no pool size" in text
    assert "how long a checkout waited" in text
    assert "null means not known, never zero" in text
    assert "This process only" in text
    assert "CANDIDATE_EXPERIMENT" not in text
    assert "snippet" not in text


def test_the_pools_text_points_to_the_sizing_tool_without_promising_a_size() -> None:
    text = SHARPIT["get_database_connection_pools"].description
    assert "call get_database_connection_pool_sizing (sharpit db pool-sizing)" in text
    assert "candidate" not in text
    assert "snippet" not in text


@pytest.mark.parametrize("name", ["get_security_report", "security_scan"])
def test_websocket_origin_wording_claims_no_inspection(name):
    # Starlette exposes no readable origin policy: sharpit inspects none, and only a WebSocket route makes a gap.
    description = SHARPIT[name].description

    assert "When the application registers a WebSocket route" in description
    assert "are inspected" not in description
