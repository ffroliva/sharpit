"""``GET {api}/runtime-insights``, ``/insights/{id}``, ``/resource-profile`` (GET, POST, stop, baseline) and the
panel's tools (BootUI ``RuntimeInsightsController``, the ``runtime-insights`` rows of ``McpToolCatalog``)."""

from __future__ import annotations

import asyncio
import io
import json
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.background import BackgroundTasks

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.cli.commands import run
from sharpit.engine import tools
from sharpit.engine.collectors.insights import profile
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.resource_profile import comparison, sampler
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.service import InsightsService, owner_digest
from sharpit.engine.collectors.insights.sqlcapture import SqlCapture
from sharpit.engine.guard import PANEL_ACCESS_DENIED
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.panels import disabled_reason, read_only_reason

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api/runtime-insights"
PROFILE = f"{API}/resource-profile"
# the four actions: tool, method, route, what the service runs
ACTIONS = {
    "start_resource_profile": ("POST", PROFILE, "start"),
    "stop_resource_profile": ("POST", f"{PROFILE}/stop", "stop"),
    "pin_resource_profile_baseline": ("POST", f"{PROFILE}/baseline", "pin_baseline"),
    "clear_resource_profile_baseline": ("DELETE", f"{PROFILE}/baseline", "clear_baseline"),
}
ACTION_ROUTES = [(method, route) for method, route, _name in ACTIONS.values()]
UI_TYPES = Path(__file__).parents[2] / "ui/src/lib/types.ts"
AI = {"source": "ai", "operation": "chat", "inputTokens": 5, "outputTokens": 7}
REPORT_KEYS = [
    "available", "unavailableReason", "window", "coverage", "checks", "observations", "limitations", "notExercised",
    "notExercisedOmitted", "exercisedOwnerCounts",
]  # fmt: skip
WINDOW_KEYS = [
    "runId", "firstEventAt", "lastEventAt", "retainedEvents", "requests", "evictedEvents", "droppedEvents",
    "recordingClears", "captureInterrupted", "unsampledRequests",
]  # fmt: skip


@dataclass(frozen=True)
class FakeKind:
    kind: str = "errors-behind-2xx"
    title: str = "Errors behind 2xx"
    minimum_tier: str = "REQUEST_ID"
    reads: frozenset[str] = frozenset({"ai"})
    optional_reads: frozenset[str] = frozenset()
    evaluate: object = field(default=lambda _snapshot: Evaluation(1, [_finding()]))


def _finding() -> Finding:
    return Finding(
        "GET /x", "GET /x", True, "repeated a SELECT 3 times", 4, 3, ["Check the call site."], ["r-1"],
        ["call site"], [["a.py:1"]], [],
    )  # fmt: skip


@pytest.fixture(autouse=True)
def _no_session_is_left() -> Iterator[None]:
    yield
    sampler.SHARED.stop()


def _client(*, seeded: bool = False, **options: Any) -> tuple[TestClient, Any]:
    app = FastAPI()
    handle = install(app, **{"enabled": "ON", "show_banner": False, "config_scan": False, **options})
    ctx = handle.context
    if seeded and ctx.capture.journal is not None:
        ctx.capture.journal.offer(AI)
        ctx.lazy("runtime-insights", lambda: InsightsService(ctx.capture.journal, [FakeKind()]))
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False), ctx


def _mcp(client: TestClient, tool: str, **arguments: Any) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return client.post("/sharpit/api/mcp", json=call).json().get("result", {})


def test_get_returns_the_report_with_every_bootui_key() -> None:
    client, _ = _client()
    response = client.get(API)
    assert response.status_code == 200
    body = response.json()
    assert list(body) == REPORT_KEYS
    assert list(body["window"]) == WINDOW_KEYS
    assert body["available"] is True
    assert len(body["checks"]) == 31


# ported: RuntimeInsightsControllerTests.sqlChecksAreUnavailableOnSpringMvcAndWebFluxWhenNoDataSourceIsTraced (disabled)
def test_get_reports_sql_capture_off_as_unavailable_through_the_route() -> None:
    client, ctx = _client(sql_trace_enabled=False)
    assert ctx.capture.journal.offer({"source": "sql", "sql": "select ?", "requestId": "r1"})
    check = next(c for c in client.get(API).json()["checks"] if c["kind"] == "safe-method-dml")
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == "SQL capture is disabled (SHARPIT_SQL_TRACE_ENABLED=false), so no statement is recorded."


def _sql_check(client: TestClient) -> dict[str, Any]:
    response = client.get(API)
    assert response.status_code == 200
    return next(c for c in response.json()["checks"] if c["kind"] == "safe-method-dml")


# ported: RuntimeInsightsService.sqlCapture (v2.3.0): a supplier that throws -> notRecorded("...could not be read")
def test_get_with_a_raising_capture_supplier_is_unavailable_and_still_200() -> None:
    client, ctx = _client()

    def boom() -> Any:
        raise RuntimeError("secret detail")

    ctx.lazy("runtime-insights", lambda: InsightsService(ctx.capture.journal, None, 5, None, boom))
    client = TestClient(client.app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)
    check = _sql_check(client)
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == (
        "Whether this application's SQL is recorded could not be read (RuntimeError), so no statement is counted."
    )


def test_the_capture_supplier_is_asked_once_per_report() -> None:
    _, ctx = _client()
    calls: list[int] = []

    def supplier() -> SqlCapture:
        calls.append(1)
        return SqlCapture.capturing()

    InsightsService(ctx.capture.journal, None, 5, None, supplier).report()
    assert len(calls) == 1


def test_the_panel_is_listed_now_that_it_is_implemented() -> None:
    client, _ = _client()
    panels = {panel["id"] for panel in client.get("/sharpit/api/panels").json()["panels"]}
    assert "runtime-insights" in panels


def test_get_with_the_journal_disabled_is_unavailable_with_the_setting_to_set() -> None:
    client, _ = _client(runtime_journal_enabled=False)
    response = client.get(API)
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert "SHARPIT_RUNTIME_JOURNAL_ENABLED" in body["unavailableReason"]


def test_insight_by_id_returns_the_observation_and_its_evidence() -> None:
    client, _ = _client(seeded=True)
    listed = client.get(API)
    assert listed.status_code == 200
    observation = listed.json()["observations"][0]
    detail = client.get(f"{API}/insights/{observation['id']}").json()
    assert detail["available"] is True
    assert detail["observation"] == observation
    assert detail["rows"] == [{"cells": ["a.py:1"]}]


def test_insight_unknown_id_answers_bootui_not_found() -> None:
    client, _ = _client(seeded=True)
    response = client.get(f"{API}/insights/conformance-unknown:0000000000")
    assert response.status_code == 200
    assert response.json()["unavailableReason"] == (
        "No observation conformance-unknown:0000000000 in this run's retained events: "
        "it may have been evicted or cleared."
    )


def test_resource_profile_get_starts_no_session() -> None:
    client, _ = _client()
    response = client.get(PROFILE)
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "IDLE"
    assert body["maxDurationSeconds"] == 30
    assert body["reason"] is None
    assert _samplers() == []


def test_resource_profile_without_the_resources_source_names_the_setting() -> None:
    client, _ = _client(runtime_journal_sources="http,sql")
    assert client.get(PROFILE).json()["reason"] == profile.RESOURCES_OFF


def _samplers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == sampler.THREAD_NAME]


def _started_since(before: set[int | None]) -> list[str]:
    """Threads started since ``before``, except AnyIO's worker pool, which grows on demand to run sync routes."""
    return [t.name for t in threading.enumerate() if t.ident not in before and t.name != "AnyIO worker thread"]


def test_a_stop_without_a_session_and_a_start_without_its_source_start_nothing() -> None:
    client, _ = _client()
    other, _ = _client(runtime_journal_sources="http,sql")
    client.get(PROFILE)  # warm-up: the first sync route starts the AnyIO worker thread, which is not a sampler
    before = {t.ident for t in threading.enumerate()}
    stopped = client.post(f"{PROFILE}/stop").json()
    refused = other.post(PROFILE).json()
    assert stopped["state"] == "IDLE"
    assert refused["state"] == "UNAVAILABLE"
    assert refused["reason"] == profile.RESOURCES_OFF
    # a thread that ends meanwhile is fine; a thread the POST started is not (a count equality flaked both ways on CI)
    assert _started_since(before) == []


def test_the_length_of_a_session_is_the_settings_and_no_argument_of_the_request() -> None:
    client, _ = _client(resources_jfr_max_duration="45s")
    running = client.post(f"{PROFILE}?seconds=600&maxDurationSeconds=600", json={"maxDurationSeconds": 600}).json()
    assert running["state"] == "RUNNING"
    assert running["maxDurationSeconds"] == 45
    assert running["endsAt"] - running["startedAt"] == 45_000
    assert len(_samplers()) == 1


def _busy(name: str) -> Callable[[], None]:
    """A function of its own name that works until the running session has sampled it."""

    def work() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            run = sampler.SHARED._run
            kept = [] if run is None else list(run.samples.requests.values())
            if any(label[1] == name for one in kept for label in list(one.frames)):
                return

    return FunctionType(work.__code__.replace(co_name=name, co_qualname=name), globals(), name, None, work.__closure__)


# ported: JfrProfilerTests.aSessionJoinsEachRequestsSamplesToItsSegmentsOnPlatformAndVirtualThreads
def test_a_session_lists_the_work_of_each_kind_of_endpoint_under_its_own_route() -> None:
    client, _ = _client()
    app = client.app
    assert isinstance(app, FastAPI)
    kinds = ("async", "sync", "background", "child")
    work = {kind: _busy(f"work_{kind}") for kind in kinds}

    @app.get("/async")
    async def on_the_loop() -> None:
        work["async"]()

    @app.get("/sync")
    def on_a_worker() -> None:
        work["sync"]()

    @app.get("/background")
    async def with_a_background_task(tasks: BackgroundTasks) -> None:
        tasks.add_task(work["background"])

    @app.get("/child")
    async def with_a_child_task() -> None:
        async def child() -> None:
            work["child"]()

        await asyncio.create_task(child())

    with client:
        assert client.post(PROFILE).json()["state"] == "RUNNING"
        for kind in kinds:
            assert client.get(f"/{kind}").status_code == 200
        done = client.post(f"{PROFILE}/stop").json()
        assert client.get(PROFILE).json() == done
    assert done["state"] == "COMPLETED"
    listed = {
        row["route"]: {frame["frame"].split(" ")[0].rpartition(".")[2] for frame in row["hotFrames"]}
        for row in done["routes"]
    }
    assert {route: names & {f"work_{kind}" for kind in kinds} for route, names in listed.items()} == {
        f"GET /{kind}": {f"work_{kind}"} for kind in kinds
    }


@pytest.mark.parametrize("end", ["uninstall", "shutdown"])
def test_a_session_ends_with_its_application(end: str) -> None:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    with client:
        assert client.post(PROFILE).json()["state"] == "RUNNING"
        assert len(_samplers()) == 1
        if end == "uninstall":
            handle.uninstall_capture()
            assert _samplers() == []
    assert _samplers() == []
    assert sampler.SHARED.session().state == "COMPLETED"


def test_no_session_starts_after_uninstall_until_the_next_startup() -> None:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    try:
        with client:
            handle.uninstall_capture()
            refused = client.post(PROFILE).json()
            assert _samplers() == []
            assert refused["state"] == "UNAVAILABLE"
            assert refused["reason"] == profile.DETACHED
        with client:
            assert client.post(PROFILE).json()["state"] == "RUNNING"
    finally:
        sampler.SHARED.stop()


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for name in ("start", "stop", "pin_baseline", "clear_baseline"):
        original = getattr(profile.ResourceProfile, name)
        monkeypatch.setattr(
            profile.ResourceProfile, name, lambda self, n=name, o=original: (calls.append(n), o(self))[1]
        )
    return calls


@pytest.mark.parametrize(("method", "route"), ACTION_ROUTES)
@pytest.mark.parametrize("options", [{"read_only": True}, {"panels": {"runtime-insights": {"read_only": True}}}])
def test_resource_profile_action_refused_read_only_handler_not_run(
    spy: list[str], method: str, route: str, options: dict[str, Any]
) -> None:
    client, _ = _client(**options)
    assert client.get(PROFILE).status_code == 200
    response = client.request(method, route)
    assert response.status_code == 403
    assert response.json()["error"] == PANEL_ACCESS_DENIED
    assert response.json()["reason"] == read_only_reason("runtime-insights", "read_only" in options)
    assert spy == []


@pytest.mark.parametrize(("method", "route"), ACTION_ROUTES)
def test_resource_profile_action_refused_when_the_panel_is_disabled(spy: list[str], method: str, route: str) -> None:
    client, _ = _client(panels={"runtime-insights": {"enabled": False}})
    assert client.get(API).status_code == 403
    refused = client.request(method, route)
    assert refused.status_code == 403
    assert refused.json()["error"] == PANEL_ACCESS_DENIED
    assert refused.json()["reason"] == disabled_reason("runtime-insights")
    assert spy == []


@pytest.mark.parametrize(("method", "route"), ACTION_ROUTES)
def test_resource_profile_action_is_404_when_sharpit_is_inactive(spy: list[str], method: str, route: str) -> None:
    client, _ = _client(enabled="OFF")
    assert client.request(method, route).status_code == 404
    assert spy == []


@pytest.mark.parametrize("gate", ["another site", "forwarded", "no token"])
@pytest.mark.parametrize(("method", "route"), ACTION_ROUTES)
def test_resource_profile_action_is_refused_by_the_guard(spy: list[str], method: str, route: str, gate: str) -> None:
    remote = {"allow_non_localhost": True, "allowed_hosts": ["localhost"], "authentication_token": "t" * 32}
    client, _ = _client(**(remote if gate == "no token" else {}))
    assert client.request(method, route).status_code in {200, 409}  # served: the refusal below is the guard's
    spy.clear()
    headers = {
        "another site": {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
        "forwarded": {"X-Forwarded-For": "203.0.113.9"},
        "no token": {"X-Forwarded-For": "203.0.113.9"},
    }[gate]
    assert client.request(method, route, headers=headers).status_code == (401 if gate == "no token" else 403)
    assert spy == []


def test_no_read_starts_anything(no_side_effects: SideEffectGuard) -> None:
    # ported: RuntimeInsightsReadPurityArchitectureTests.onlyTheProfileResourcesActionStartsAJfrSession
    no_side_effects.unblock_network()
    client, _ = _client(seeded=True, mcp_enabled="ON")
    with client:
        no_side_effects.block_network()
        client.get("/sharpit/api/panels")  # the portal's worker thread starts with the first sync route
        before = {t.ident for t in threading.enumerate()}
        listed = client.get(API)
        assert listed.status_code == 200
        observation = listed.json()["observations"][0]
        assert client.get(f"{API}/insights/{observation['id']}").status_code == 200
        assert client.get(PROFILE).status_code == 200
        assert _mcp(client, "get_resource_profile").get("isError") is False
        assert _mcp(client, "get_runtime_insights").get("isError") is False
        assert _mcp(client, "get_runtime_insight", id=observation["id"]).get("isError") is False
        assert _started_since(before) == []
    assert no_side_effects.violations == []


def test_insights_tool_answers_the_agent_list_with_the_bootui_default_limit() -> None:
    client, _ = _client(seeded=True, mcp_enabled="ON")
    listed = _mcp(client, "get_runtime_insights").get("structuredContent", {})
    assert listed.get("available") is True
    assert [o["kind"] for o in listed["observations"]] == ["errors-behind-2xx"]
    assert listed["observations"][0]["exemplarRequestId"] == "r-1"
    assert listed["observations"][0]["verify"] == "Check the call site."
    steps = {step["tool"]: step for step in listed["next"]}
    assert steps["get_runtime_insight"]["arguments"] == {"id": listed["observations"][0]["id"]}
    assert steps["get_request_profile"]["arguments"] == {"id": "r-1"}


def test_insight_tool_answers_the_agent_detail() -> None:
    client, _ = _client(seeded=True, mcp_enabled="ON")
    listed = client.get(API)
    assert listed.status_code == 200
    observation = listed.json()["observations"][0]
    shown = _mcp(client, "get_runtime_insight", id=observation["id"]).get("structuredContent", {})
    assert shown.get("available") is True
    assert shown["observation"]["id"] == observation["id"]
    assert shown["whatToCheck"] == ["Check the call site."]
    assert shown["rows"] == [{"cells": ["a.py:1"]}]


def test_insight_tool_unknown_id_is_a_tool_error_naming_the_list_call() -> None:
    client, _ = _client(seeded=True, mcp_enabled="ON")
    result = _mcp(client, "get_runtime_insight", id="x:0000000000")
    assert result.get("isError") is True
    assert "List the current observation ids with get_runtime_insights." in result.get("content", [{}])[0].get(
        "text", ""
    )


def test_cli_insights_list_and_show_are_registered() -> None:
    client, _ = _client(cli_enabled=True)
    commands = {tool["name"]: tool["command"] for tool in client.get("/sharpit/api/cli").json()["tools"]}
    assert commands.get("get_runtime_insights") == "insights list"
    assert commands.get("get_runtime_insight") == "insights show"


# ported: AbstractMcpConformanceTest.testMcpRuntimeInsightsToolsAnswerCompactFactsThatSayWhyInsteadOfEmptySuccesses
def test_mcp_get_runtime_insights_carries_integer_evidence_counters() -> None:
    client, _ = _client(seeded=True, mcp_enabled="ON")
    structured = _mcp(client, "get_runtime_insights", limit=3).get("structuredContent", {})
    assert "coverage" in structured
    assert "checksNotRun" in structured
    assert isinstance(structured["insufficient"], int)
    assert not isinstance(structured["insufficient"], bool)
    assert isinstance(structured["partial"], int)
    assert not isinstance(structured["partial"], bool)
    assert len(structured["observations"]) <= 3


# ported: AbstractCliConformanceTest.testCliRuntimeInsightsCommandsAnswerOnEveryStack
def test_cli_get_runtime_insights_carries_integer_evidence_counters() -> None:
    client, _ = _client(seeded=True, cli_enabled=True)
    response = client.post("/sharpit/api/cli/tools/get_runtime_insights", json={"query": "", "limit": 2})
    assert response.status_code == 200
    body = response.json()
    assert "coverage" in body
    assert isinstance(body["insufficient"], int)
    assert not isinstance(body["insufficient"], bool)
    assert isinstance(body["partial"], int)
    assert not isinstance(body["partial"], bool)
    assert len(body["observations"]) <= 2


def test_mcp_and_cli_get_runtime_insights_emit_complete_window_evaluated_checks_and_all_only_owners() -> None:
    client, ctx = _client(seeded=True, mcp_enabled="ON", cli_enabled=True)
    ctx.capture.journal.offer(
        {
            "source": "http", "requestId": "r-1", "route": "GET /api/orders", "routeTemplate": "/api/orders",
            "method": "GET", "path": "/api/orders", "status": 200, "durationNanos": 1_000_000,
            "epochMillis": 1_700_000_000_000, "startNanos": 1_000,
        }
    )  # fmt: skip
    expected_owners = {owner_digest("GET /api/orders"): 1}

    http_report = client.get(API).json()
    assert http_report["window"]["recordingClears"] == 0
    assert http_report["window"]["captureInterrupted"] is False
    assert http_report["window"]["unsampledRequests"] == 0
    assert http_report["exercisedOwnerCounts"] == expected_owners

    mcp_default = _mcp(client, "get_runtime_insights").get("structuredContent", {})
    assert mcp_default.get("evaluatedChecks") == ["errors-behind-2xx"]
    assert mcp_default.get("completeWindow") is True
    assert mcp_default.get("exercisedOwnerCounts") == {}

    mcp_all = _mcp(client, "get_runtime_insights", query="all").get("structuredContent", {})
    assert mcp_all.get("evaluatedChecks") == ["errors-behind-2xx"]
    assert mcp_all.get("completeWindow") is True
    assert mcp_all.get("exercisedOwnerCounts") == expected_owners

    cli_all = client.post("/sharpit/api/cli/tools/get_runtime_insights", json={"query": "all"}).json()
    assert cli_all.get("evaluatedChecks") == ["errors-behind-2xx"]
    assert cli_all.get("completeWindow") is True
    assert cli_all.get("exercisedOwnerCounts") == expected_owners


# ---- the resource profile by HTTP, MCP and command line --------------------------------------------------------------

KEY = "AKIA" + "IOSFODNN7EXAMPLE"  # the example key of the AWS documentation
Work = dict[str, tuple[str, str, int]]  # route -> module, function, samples


def _cli(client: TestClient, tool: str, **arguments: Any) -> Any:
    return client.post(f"/sharpit/api/cli/tools/{tool}", json=arguments)


def _ways_out(client: TestClient, **arguments: Any) -> dict[str, Any]:
    """What the profile's three readers are answered. The route takes no query, as in BootUI."""
    return {
        "http": client.get(PROFILE).json(),
        "mcp": _mcp(client, "get_resource_profile", **arguments).get("structuredContent"),
        "cli": _cli(client, "get_resource_profile", **arguments).json(),
    }


def _session(client: TestClient, ctx: Any, monkeypatch: pytest.MonkeyPatch, work: Work) -> Any:
    """One finished session with canned readings, started and stopped by HTTP."""
    filled = threading.Event()
    for route in work:
        ctx.capture.journal.offer(
            {"source": "http", "requestId": route, "route": route, "method": "GET", "status": 200, "durationNanos": 1}
        )

    def tick(samples: StackSamples) -> None:
        if not filled.is_set():
            for route, (module, function, count) in work.items():
                for _ in range(count):
                    samples.add(route, (module, function, 7, "orders.py"))
            filled.set()

    monkeypatch.setattr(StackSamples, "tick", tick)
    assert client.post(PROFILE).json()["state"] == "RUNNING"
    assert filled.wait(10)
    return client.post(f"{PROFILE}/stop").json()


ALL_ON = {"mcp_enabled": "ON", "cli_enabled": True}


def test_the_five_tools_are_in_the_catalogue_with_their_commands() -> None:
    client, _ = _client(**ALL_ON)
    listed = {tool["name"]: tool for tool in client.get("/sharpit/api/cli").json()["tools"]}
    shown = {name: (tool["command"], tool["schema"], tool["action"]) for name, tool in listed.items()}
    assert {name: row for name, row in shown.items() if "resource_profile" in name} == {
        "get_resource_profile": ("resource-profile status", "QUERY", False),
        "start_resource_profile": ("resource-profile start", "NONE", True),
        "stop_resource_profile": ("resource-profile stop", "NONE", True),
        "pin_resource_profile_baseline": ("resource-profile baseline pin", "NONE", True),
        "clear_resource_profile_baseline": ("resource-profile baseline clear", "NONE", True),
    }


def test_the_tool_texts_name_the_setting_the_samples_and_the_approval() -> None:
    texts = {tool.name: tool.description for tool in tools.TOOLS if "resource_profile" in tool.name}
    assert len(texts) == 5
    for name, text in texts.items():
        assert "JFR" not in text.replace("SHARPIT_RESOURCES_JFR_MAX_DURATION", "")
        assert "BootUI" not in text
        assert ("approval" in text) is (name != "get_resource_profile"), name
    assert "SHARPIT_RESOURCES_JFR_MAX_DURATION (default 30s)" in texts["start_resource_profile"]
    assert "stacks of Python threads that are not waiting" in texts["start_resource_profile"]


# ported: AbstractCliConformanceTest.testLowFootprintControlsPreserveRealCaptureLifecycleWithoutMcp
def test_a_start_by_tool_is_refused_while_low_footprint_mode_holds_the_recording(spy: list[str]) -> None:
    client, _ = _client(**ALL_ON)
    assert _cli(client, "enable_low_footprint").status_code == 200
    refused = _cli(client, "start_resource_profile")
    assert refused.status_code == 409
    assert "disable_low_footprint" in refused.json()["error"]
    assert spy == []
    assert _cli(client, "disable_low_footprint").status_code == 200
    assert _cli(client, "start_resource_profile").json()["state"] == "RUNNING"


GATES: dict[str, tuple[dict[str, Any], str]] = {
    "sharpit read-only": ({"read_only": True}, read_only_reason("runtime-insights", True)),
    "panel read-only": (
        {"panels": {"runtime-insights": {"read_only": True}}},
        read_only_reason("runtime-insights", False),
    ),
    "panel disabled": ({"panels": {"runtime-insights": {"enabled": False}}}, disabled_reason("runtime-insights")),
}


@pytest.mark.parametrize("gate", list(GATES))
@pytest.mark.parametrize("tool", list(ACTIONS))
def test_an_action_by_command_line_is_refused_with_the_reason_of_its_gate(spy: list[str], tool: str, gate: str) -> None:
    options, reason = GATES[gate]
    client, _ = _client(**ALL_ON, **options)
    refused = _cli(client, tool)
    assert (refused.status_code, refused.json()) == (403, {"error": reason})
    assert spy == []


@pytest.mark.parametrize("tool", list(ACTIONS))
def test_an_action_with_the_command_line_off_is_refused(spy: list[str], tool: str) -> None:
    client, _ = _client(cli_enabled=False)
    refused = _cli(client, tool)
    assert (refused.status_code, refused.json()) == (503, {"error": tools.CLI_DISABLED_MESSAGE})
    assert spy == []


@pytest.mark.parametrize("gate", list(GATES))
@pytest.mark.parametrize("tool", list(ACTIONS))
def test_an_action_by_mcp_is_refused_with_the_reason_of_its_gate(spy: list[str], tool: str, gate: str) -> None:
    options, reason = GATES[gate]
    client, _ = _client(**ALL_ON, **options)
    refused = _mcp(client, tool)
    assert refused.get("isError") is True
    assert refused["content"][0]["text"] == reason
    assert spy == []


@pytest.mark.parametrize("tool", ["get_resource_profile", *ACTIONS])
def test_a_tool_with_mcp_off_is_refused(spy: list[str], tool: str) -> None:
    client, _ = _client(mcp_enabled="OFF")
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    assert client.post("/sharpit/api/mcp", json=call).json()["error"]["code"] == tools.SERVER_DISABLED
    assert spy == []


def test_the_whole_flow_by_mcp() -> None:
    client, _ = _client(**ALL_ON)
    refused = _mcp(client, "pin_resource_profile_baseline")
    assert refused.get("isError") is True
    assert refused["content"][0]["text"] == comparison.PIN_WITHOUT_SESSION_REASON

    def answered(tool: str) -> Any:
        return _mcp(client, tool)["structuredContent"]

    assert answered("start_resource_profile")["state"] == "RUNNING"
    assert answered("stop_resource_profile")["state"] == "COMPLETED"
    assert answered("pin_resource_profile_baseline")["baselinePinned"] is True
    assert answered("start_resource_profile")["state"] == "RUNNING"
    assert answered("stop_resource_profile")["comparison"]["baselineSource"] == "PINNED"
    assert answered("clear_resource_profile_baseline")["baselinePinned"] is False


def test_the_read_answers_on_a_read_only_panel_and_not_on_a_disabled_one() -> None:
    client, _ = _client(**ALL_ON, panels={"runtime-insights": {"read_only": True}})
    assert {way: (body or {}).get("state") for way, body in _ways_out(client).items()} == dict.fromkeys(
        ("http", "mcp", "cli"), "IDLE"
    )
    client, _ = _client(**ALL_ON, panels={"runtime-insights": {"enabled": False}})
    reason = disabled_reason("runtime-insights")
    assert client.get(PROFILE).json()["reason"] == reason
    refused = _mcp(client, "get_resource_profile")
    assert refused.get("isError") is True
    assert refused["content"][0]["text"] == reason
    assert _cli(client, "get_resource_profile").json() == {"error": reason}


def test_a_refused_baseline_is_a_409_with_the_text_of_the_service() -> None:
    client, _ = _client(**ALL_ON)
    without = {"error": comparison.PIN_WITHOUT_SESSION_REASON}
    pinned = client.post(f"{PROFILE}/baseline")
    assert (pinned.status_code, pinned.json()) == (409, without)
    by_tool = _cli(client, "pin_resource_profile_baseline")
    assert (by_tool.status_code, by_tool.json()) == (409, without)
    cleared = client.delete(f"{PROFILE}/baseline")
    assert (cleared.status_code, cleared.json().get("baselinePinned")) == (200, False)
    off, _ = _client(**ALL_ON, runtime_journal_sources="http,sql")
    for tool, (method, route, name) in ACTIONS.items():
        if name.endswith("_baseline"):
            for refused in (off.request(method, route), _cli(off, tool)):
                assert (refused.status_code, refused.json()) == (409, {"error": profile.RESOURCES_OFF})


def test_the_read_starts_nothing_before_during_and_after_a_session(
    no_side_effects: SideEffectGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_side_effects.unblock_network()
    client, ctx = _client(**ALL_ON)
    with client:
        no_side_effects.block_network()
        client.get("/sharpit/api/panels")

        def read(state: str) -> None:
            before = {t.ident for t in threading.enumerate()}
            assert {way: (body or {}).get("state") for way, body in _ways_out(client).items()} == dict.fromkeys(
                ("http", "mcp", "cli"), state
            )
            assert _started_since(before) == []

        read("IDLE")
        _session(client, ctx, monkeypatch, {"GET /a": ("app.orders", "load", 1)})
        read("COMPLETED")
        client.post(PROFILE)
        read("RUNNING")
        assert len(_samplers()) == 1
        client.post(f"{PROFILE}/stop")
    assert no_side_effects.violations == []


def test_the_query_of_the_tool_filters_and_the_route_takes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = _client(**ALL_ON)
    work: Work = {"GET /a": ("app.orders", "load", 5), "GET /b": ("app.orders", "save", 5)}
    _session(client, ctx, monkeypatch, work)
    ways = _ways_out(client, query="save")
    for way in ("mcp", "cli"):
        assert [row["route"] for row in (ways[way] or {}).get("routes", [])] == ["GET /b"], way
    assert len(client.get(f"{PROFILE}?query=save").json()["routes"]) == 2


def test_metadata_only_shows_no_name_of_the_code_on_any_way_out(monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = _client(**ALL_ON, expose_values="FULL")
    _session(client, ctx, monkeypatch, {"GET /a": ("hidden_module", "hidden_first", 9)})
    assert client.post(f"{PROFILE}/baseline").status_code == 200
    _session(client, ctx, monkeypatch, {"GET /a": ("hidden_module", "hidden_second", 9)})
    assert all("hidden_second" in json.dumps(body) for body in _ways_out(client).values())
    profile.resource_profile(ctx)._masker = Masker(Exposure.METADATA_ONLY, True)
    for way, body in _ways_out(client).items():
        assert body["comparison"]["baselineSource"] == "PINNED", way
        assert "hidden_" not in json.dumps(body), way
        assert "orders.py" not in json.dumps(body), way


@pytest.mark.parametrize("secret", [KEY, "declared-console-token"], ids=["known", "declared"])
def test_a_secret_in_a_name_of_the_code_is_masked_on_every_way_out(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    client, ctx = _client(**ALL_ON, authentication_token="declared-console-token")
    _session(client, ctx, monkeypatch, {"GET /a": ("app.orders", "load", 9)})
    _session(client, ctx, monkeypatch, {"GET /a": (f"tenants.{secret}", f"load_{secret}", 9)})
    for way, body in _ways_out(client).items():
        assert body is not None, way
        changes = body["comparison"]["routes"][0]["frameChanges"]
        assert {change["status"] for change in changes} == {"NEW", "GONE"}, way
        assert "******" in json.dumps(changes), way
        assert secret not in json.dumps(body), way


# ---- the keys the screen reads ---------------------------------------------------------------------------------------


def _interface(name: str) -> dict[str, str]:
    """The keys and types of one interface of the screen."""
    body = UI_TYPES.read_text("utf-8").partition(f"export interface {name} {{")[2].partition("}")[0]
    return dict(re.findall(r"^  (\w+): ([^;]+);$", body, re.MULTILINE))


def _assert_shape(value: Any, declared: str, where: str) -> None:
    """``value`` has the keys the screen's type declares, all the way down."""
    base = declared.removesuffix(" | null").removesuffix("[]")
    if value is None:
        assert "| null" in declared, where
        return
    if not base.startswith("RuntimeResourceProfile"):
        return
    keys = _interface(base)
    assert keys, base
    for item in value if declared.endswith("[]") else [value]:
        assert set(item) == set(keys), where
        for key, kind in keys.items():
            _assert_shape(item[key], kind, f"{where}.{key}")


def test_every_key_the_screen_reads_is_in_the_answer_of_each_state(monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = _client(**ALL_ON)
    off, _ = _client(runtime_journal_sources="http,sql")
    states = [client.get(PROFILE).json(), off.get(PROFILE).json()]
    states.append(_session(client, ctx, monkeypatch, {"GET /a": ("app.orders", "load", 9)}))
    assert states[-1]["comparison"] is None
    states.append(_session(client, ctx, monkeypatch, {"GET /a": ("app.orders", "save", 9)}))
    assert states[-1]["comparison"]["routes"][0]["frameChanges"]
    states.append(client.post(f"{PROFILE}/baseline").json())
    states.append(client.post(PROFILE).json())
    client.post(f"{PROFILE}/stop")

    def broken(_samples: StackSamples) -> None:
        raise ValueError

    monkeypatch.setattr(StackSamples, "tick", broken)
    client.post(PROFILE)
    for thread in _samplers():
        thread.join(10)
    states.append(client.get(PROFILE).json())
    assert [shown.get("state") for shown in states] == [
        "IDLE", "UNAVAILABLE", "COMPLETED", "COMPLETED", "COMPLETED", "RUNNING", "FAILED",
    ]  # fmt: skip
    for shown in states:
        _assert_shape(shown, "RuntimeResourceProfile", shown["state"])


# ---- the whole flow by the command line ------------------------------------------------------------------------------


@contextmanager
def _served(app: FastAPI) -> Iterator[str]:
    """``app`` on a port of its own; nothing else runs in the test's process that could answer for it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_config=None))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


# ported: AbstractCliConformanceTest.testCliResourceProfileLifecycleAndBaselineComparison
def test_the_whole_flow_by_the_command_line_against_a_running_application() -> None:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False)

    with _served(app) as url:

        def sharpit(*command: str) -> tuple[int, Any]:
            out, err = io.StringIO(), io.StringIO()
            code = run(["--url", url, "--json", "resource-profile", *command], {}, False, out, err)
            return code, json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

        code, idle = sharpit("status")
        assert code == 0, idle
        assert idle["state"] == "IDLE"
        code, refused = sharpit("baseline", "pin")
        assert code != 0
        assert comparison.PIN_WITHOUT_SESSION_REASON in str(refused)
        assert sharpit("start")[1]["state"] == "RUNNING"
        assert sharpit("stop")[1]["state"] == "COMPLETED"
        assert sharpit("baseline", "pin")[1]["baselinePinned"] is True
        assert sharpit("start")[1]["baselinePinned"] is True
        code, stopped = sharpit("stop")
        assert (code, stopped["state"]) == (0, "COMPLETED")
        assert stopped["comparison"]["baselineSource"] == "PINNED"
        code, cleared = sharpit("baseline", "clear")
        assert (code, cleared["baselinePinned"], cleared["comparison"]) == (0, False, None)
