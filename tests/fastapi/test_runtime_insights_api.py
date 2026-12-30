"""``GET {api}/runtime-insights``, ``/insights/{id}``, ``/resource-profile`` (GET, POST, stop) and the two read tools
(BootUI ``RuntimeInsightsController``, ``McpToolCatalog`` rows ``get_runtime_insights`` and ``get_runtime_insight``)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import FunctionType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.background import BackgroundTasks

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.insights import profile
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.resource_profile import sampler
from sharpit.engine.collectors.insights.service import InsightsService, owner_digest
from sharpit.engine.collectors.insights.sqlcapture import SqlCapture
from sharpit.engine.guard import PANEL_ACCESS_DENIED

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api/runtime-insights"
PROFILE = f"{API}/resource-profile"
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


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for name in ("start", "stop"):
        original = getattr(profile.ResourceProfile, name)
        monkeypatch.setattr(
            profile.ResourceProfile, name, lambda self, n=name, o=original: (calls.append(n), o(self))[1]
        )
    return calls


@pytest.mark.parametrize("suffix", ["", "/stop"])
@pytest.mark.parametrize("options", [{"read_only": True}, {"panels": {"runtime-insights": {"read_only": True}}}])
def test_resource_profile_post_refused_read_only_handler_not_run(
    spy: list[str], suffix: str, options: dict[str, Any]
) -> None:
    client, _ = _client(**options)
    assert client.get(PROFILE).status_code == 200
    response = client.post(PROFILE + suffix)
    assert response.status_code == 403
    assert response.json()["error"] == PANEL_ACCESS_DENIED
    assert "read-only" in response.json()["reason"]
    assert spy == []


@pytest.mark.parametrize("suffix", ["", "/stop"])
def test_resource_profile_post_refused_when_the_panel_is_disabled(spy: list[str], suffix: str) -> None:
    client, _ = _client(panels={"runtime-insights": {"enabled": False}})
    assert client.get(API).status_code == 403
    assert client.post(PROFILE + suffix).status_code == 403
    assert spy == []


@pytest.mark.parametrize("suffix", ["", "/stop"])
def test_resource_profile_post_is_404_when_sharpit_is_inactive(spy: list[str], suffix: str) -> None:
    client, _ = _client(enabled="OFF")
    assert client.post(PROFILE + suffix).status_code == 404
    assert spy == []


@pytest.mark.parametrize("suffix", ["", "/stop"])
def test_resource_profile_post_is_refused_from_another_site(spy: list[str], suffix: str) -> None:
    client, _ = _client()
    assert client.get(PROFILE).status_code == 200  # the route is served: the refusal below is the guard's
    response = client.post(PROFILE + suffix, headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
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
