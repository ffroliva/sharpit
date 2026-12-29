"""``get_side_effects`` over MCP and the CLI: advertised only while a side-effects sensor records.

adapted from: AbstractCliConformanceTest.testCliAgentCommandsSayTheAgentIsNotAttachedAndTheOthersAreNotServed
(BootUI v2.5.0), the side-effects tool only.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI, Request
from sharpit import install
from sharpit.engine.sensors import audit
from sharpit.engine.testsession.runtime_gate import SINK_KIND, GateResult, evaluate
from sharpit.fastapi.adapter import SharpitHandle

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
TOOL = "get_side_effects"
SEEDED = "cnry7Q4x"
SECRET_NAME = "AKIAIOSFODNN7EXAMPLE"
UNAVAILABLE_PREFIX = "Tool not available in this application: "


class Hook:
    def __init__(self) -> None:
        self.hooks: list[Any] = []

    def __call__(self, hook: Any) -> None:
        self.hooks.append(hook)

    def fire(self, event: str, *args: Any) -> None:
        for hook in self.hooks:
            hook(event, args)


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hook]:
    recorder = Hook()
    monkeypatch.setattr(audit.hub, "_add_hook", recorder)
    monkeypatch.setattr(audit.hub, "_installed", False)
    yield recorder
    audit.hub.release()


def _app(tmp_path: Path, hook: Hook, **options: Any) -> tuple[FastAPI, SharpitHandle]:
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        mcp_enabled="ON",
        state_dir=str(tmp_path / "state"),
        **options,
    )

    @app.get("/read/{name}")
    def read_path(name: str) -> str:
        hook.fire("open", f"reports/{name}.csv", "r", 0)
        return name

    @app.get("/read")
    def read_named(request: Request) -> str:
        for value in request.query_params.values():
            hook.fire("open", f"reports/{value}.csv", "r", 0)
        return "ok"

    return app, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)


def _rpc(client: TestClient, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return client.post(f"{API}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).json()


def _mcp_names(client: TestClient) -> set[str]:
    return {tool["name"] for tool in _rpc(client, "tools/list")["result"]["tools"]}


def _cli_names(client: TestClient) -> set[str]:
    return {tool["name"] for tool in client.get(f"{API}/cli").json()["tools"]}


def _mcp_call(client: TestClient, **arguments: Any) -> dict[str, Any]:
    answer = _rpc(client, "tools/call", {"name": TOOL, "arguments": arguments})
    assert "error" not in answer, answer
    return answer["result"]["structuredContent"]


def _cli_call(client: TestClient, **arguments: Any) -> dict[str, Any]:
    response = client.post(f"{API}/cli/tools/{TOOL}", json=arguments)
    assert response.status_code == 200, response.text
    return response.json()


def test_get_side_effects_is_listed_only_while_a_side_effects_sensor_records(tmp_path: Path, hook: Hook) -> None:
    # scenario row 15
    bare, _ = _app(tmp_path, hook)
    with _client(bare) as client:
        assert TOOL not in _mcp_names(client)
        answer = _rpc(client, "tools/call", {"name": TOOL, "arguments": {}})
    assert answer["error"]["message"].startswith(f"{UNAVAILABLE_PREFIX}{TOOL}.")
    assert "Requires the sharpit agent" in answer["error"]["message"]

    app, handle = _app(tmp_path, hook, agent_sensors=("files",))
    with _client(app) as client:
        assert TOOL in _mcp_names(client)
        assert TOOL in {tool["name"] for tool in client.get(f"{API}/mcp-server").json()["tools"]}
        lane = handle.context.capture.sensors
        assert lane is not None
        lane.detach()
        assert TOOL not in _mcp_names(client)
        assert "error" in _rpc(client, "tools/call", {"name": TOOL, "arguments": {}})
        lane.attach()
        assert TOOL in _mcp_names(client)
        lane.switch("files", False)
        assert TOOL not in _mcp_names(client)
    handle.uninstall_capture()


def test_the_live_cli_catalogue_lists_side_effects_only_while_a_sensor_records_and_404s_otherwise(
    tmp_path: Path, hook: Hook
) -> None:
    # adapted from: AbstractCliConformanceTest.testCliAgentCommandsSayTheAgentIsNotAttachedAndTheOthersAreNotServed
    bare, _ = _app(tmp_path, hook)
    with _client(bare) as client:
        assert TOOL not in _cli_names(client)
        refused = client.post(f"{API}/cli/tools/{TOOL}", json={})
    assert refused.status_code == 404
    assert TOOL in refused.json()["error"]

    app, handle = _app(tmp_path, hook, agent_sensors=("processes",))
    with _client(app) as client:
        listed = {tool["name"]: tool for tool in client.get(f"{API}/cli").json()["tools"]}
        assert listed[TOOL]["command"] == "side-effects"
        assert listed[TOOL]["schema"] == "QUERY_LIMIT"
        assert listed[TOOL]["panel"] == "side-effects"
        assert client.get(f"{API}/cli").json()["toolCount"] == len(listed)
        assert _cli_call(client)["available"] is True
        lane = handle.context.capture.sensors
        assert lane is not None
        lane.detach()
        assert TOOL not in _cli_names(client)
        assert client.post(f"{API}/cli/tools/{TOOL}", json={}).status_code == 404
    handle.uninstall_capture()


def test_the_bundled_cli_manifest_lists_side_effects_always() -> None:
    manifest = json.loads(
        (Path(__file__).parents[2] / "src" / "sharpit" / "cli" / "tools.json").read_text(encoding="utf-8")
    )
    entry = next((tool for tool in manifest["tools"] if tool["name"] == TOOL), {})
    assert entry.get("command") == "side-effects"
    assert entry.get("arguments") == ["query", "limit"]


def _seed(client: TestClient) -> None:
    assert client.get(f"/read/{SEEDED}").status_code == 200
    assert client.get(f"/read?{SECRET_NAME}={SEEDED}x").status_code == 200


def _sinks_app(tmp_path: Path, hook: Hook) -> tuple[FastAPI, SharpitHandle]:
    return _app(
        tmp_path,
        hook,
        agent_sensors=("processes", "files", "security-sinks"),
        agent_security_sinks_request_values=True,
    )


def test_mcp_and_cli_side_effects_answer_the_same_rows(tmp_path: Path, hook: Hook) -> None:
    # scenario row 16
    app, handle = _sinks_app(tmp_path, hook)
    with _client(app) as client:
        _seed(client)
        for arguments in ({}, {"query": "files"}, {"query": "security-sinks", "limit": 1}, {"query": "name"}):
            assert _mcp_call(client, **arguments) == _cli_call(client, **arguments)
        rows = _mcp_call(client, query="security-sinks")["rows"]
    handle.uninstall_capture()
    assert {row["sensor"] for row in rows} == {"security-sinks"}
    assert {row["parameter"] for row in rows} >= {"name"}


def test_the_tool_leaks_neither_a_request_value_nor_a_secret_looking_name(tmp_path: Path, hook: Hook) -> None:
    app, handle = _sinks_app(tmp_path, hook)
    with _client(app) as client:
        _seed(client)
        bodies = [
            json.dumps(call(client, **arguments))
            for call in (_mcp_call, _cli_call)
            for arguments in ({}, {"query": "files"}, {"query": "security-sinks"}, {"query": "name"})
        ]
        asked = _mcp_call(client, query=SEEDED)
        shown = _mcp_call(client, query="security-sinks")
    handle.uninstall_capture()
    assert shown["matched"] >= 2
    assert all(SEEDED not in body for body in bodies)
    assert all(SECRET_NAME not in body for body in bodies)
    assert asked["matched"] == 0


@pytest.mark.parametrize("request_values", [True, False])
def test_the_tools_state_how_far_request_values_were_matched(tmp_path: Path, hook: Hook, request_values: bool) -> None:
    # adapted from: SideEffectsService.agentReport
    app, handle = _app(
        tmp_path,
        hook,
        agent_sensors=("processes", "files", "security-sinks"),
        agent_security_sinks_request_values=request_values,
    )
    with _client(app) as client:
        _seed(client)
        reports = [call(client, query="security-sinks") for call in (_mcp_call, _cli_call)]
    handle.uninstall_capture()
    told = [
        [report[key] for key in ("requestValueMatching", "requestValuesHeld", "requestValueChecks")]
        for report in reports
    ]
    assert told == [[True, 2, 2] if request_values else [False, -1, -1]] * 2


def test_matching_that_is_set_but_has_no_sensor_reports_unknown_figures(tmp_path: Path, hook: Hook) -> None:
    app, handle = _app(tmp_path, hook, agent_sensors=("files",), agent_security_sinks_request_values=True)
    with _client(app) as client:
        _seed(client)
        report = _mcp_call(client)
    handle.uninstall_capture()
    keys = ("requestValueMatching", "requestValuesHeld", "requestValueChecksSkipped", "requestValueChecks")
    assert [report[key] for key in keys] == [False, -1, -1, -1]
    assert [line for line in report["limitations"] if line.startswith("Request-value matching: ")] == []


@pytest.mark.parametrize("how", ["sync", "async", "task", "thread"])
def test_a_credential_value_is_redacted_wherever_the_request_runs_its_code(
    tmp_path: Path, hook: Hook, how: str
) -> None:
    # adapted from: RequestValues.bridgeSensitiveName, whose value BootUI does not hold and so does not redact
    app, handle = _sinks_app(tmp_path, hook)

    def read(value: str) -> None:
        hook.fire("open", f"reports/{value}.csv", "r", 0)

    async def read_async(value: str) -> None:
        await asyncio.sleep(0)
        read(value)

    @app.get("/sync")
    def in_sync(token: str) -> None:
        read(token)

    @app.get("/async")
    async def in_async(token: str) -> None:
        await read_async(token)

    @app.get("/task")
    async def in_task(token: str) -> None:
        await asyncio.create_task(read_async(token))

    @app.get("/thread")
    async def in_thread(token: str) -> None:
        await asyncio.to_thread(read, token)

    with _client(app) as client:
        assert client.get(f"/{how}?token={SEEDED}").status_code == 200
        files = _mcp_call(client, query="files")
        sinks = _mcp_call(client, query="security-sinks")
    handle.uninstall_capture()
    assert files["matched"] == 1
    assert SEEDED not in json.dumps(files)
    assert sinks["rows"] == []


@pytest.mark.usefixtures("no_early_sqlite")
@pytest.mark.parametrize(
    "query",
    ["token=" + "plain-" * 50, "&".join(f"p{i}=value{i:02d}" for i in range(32)) + "&token=plainword"],
    ids=["too long", "past the last value held"],
)
def test_a_credential_value_that_is_shown_as_it_is_is_told(tmp_path: Path, hook: Hook, query: str) -> None:
    app, handle = _sinks_app(tmp_path, hook)

    @app.get("/open")
    def open_token(token: str) -> None:
        hook.fire("open", f"reports/{token}.csv", "r", 0)

    with _client(app) as client:
        assert client.get(f"/open?{query}").status_code == 200
        report = _mcp_call(client, query="files")
    handle.uninstall_capture()
    assert "plain" in report["rows"][0]["target"]
    told = [line for line in report["limitations"] if line.startswith("Request-value matching: ")]
    assert " 1 values of a parameter named exactly like a credential were not held and can be shown" in told[0]
    assert report["requestValueGaps"] == {"credentialsNotCompared": 1}
    assert report["requestValueChecksSkipped"] == 1


@pytest.mark.usefixtures("no_early_sqlite")
@pytest.mark.parametrize(
    "query",
    [
        "&".join(f"p{i}=v{i % 3}" for i in range(64)) + "&token=plainword",
        "&".join(["p=" + "y" * 250] * 34) + "&token=plainword",
        "token=plain%zzword",
    ],
    ids=["65th parameter", "past 8 KB", "not decodable"],
)
def test_a_credential_value_that_was_not_read_is_a_skipped_check(tmp_path: Path, hook: Hook, query: str) -> None:
    app, handle = _sinks_app(tmp_path, hook)

    @app.get("/open")
    def open_token(token: str) -> None:
        hook.fire("open", f"reports/{token}.csv", "r", 0)

    with _client(app) as client:
        assert client.get(f"/open?{query}").status_code == 200
        report = _mcp_call(client, query="files")
    handle.uninstall_capture()
    assert "plain" in report["rows"][0]["target"]
    told = [line for line in report["limitations"] if line.startswith("Request-value matching: ")]
    assert "named exactly like a credential" not in told[0]
    assert " 1 query strings or parameters were not read" in told[0]
    assert report["requestValueChecksSkipped"] == 1


@pytest.mark.usefixtures("no_early_sqlite")
def test_a_short_value_that_reaches_a_file_is_in_no_figure(tmp_path: Path, hook: Hook) -> None:
    app, handle = _sinks_app(tmp_path, hook)
    with _client(app) as client:
        assert client.get("/read?q=../&other=alpha").status_code == 200
        report = _mcp_call(client, query="security-sinks")
    handle.uninstall_capture()
    assert {row["parameter"] for row in report["rows"]} == {"other"}
    assert report["requestValueChecks"] == 2
    assert report["requestValueChecksSkipped"] == 0


def test_the_limit_argument_is_validated_and_clamped(tmp_path: Path, hook: Hook) -> None:
    app, handle = _sinks_app(tmp_path, hook)
    with _client(app) as client:
        _seed(client)
        assert len(_mcp_call(client, limit=1)["rows"]) == 1
        assert len(_mcp_call(client, limit=10_000)["rows"]) >= 1
        refused = client.post(f"{API}/cli/tools/{TOOL}", json={"limit": -1})
        long_query = _mcp_call(client, query="x\u0007" * 5000)
    handle.uninstall_capture()
    assert refused.status_code == 400
    assert long_query["matched"] == 0


SAMPLED = {
    "runtime_journal_sampling_enabled": True,
    "runtime_journal_sampling_threshold_per_second": 1,
    "runtime_journal_sampling_target_per_second": 1,
    "runtime_journal_sampling_per_route_floor_per_second": 1,
}


def _gate(tmp_path: Path, hook: Hook, *paths: str, **options: Any) -> GateResult:
    """The runtime gate over what the two tools of a running application answer."""
    sensors = {"agent_sensors": ("processes", "files", "security-sinks"), "agent_security_sinks_request_values": True}
    app, handle = _app(tmp_path, hook, **{**sensors, **options})

    @app.get("/fixed/{name}")
    def open_fixed(name: str) -> str:
        hook.fire("open", "reports/monthly-summary.csv", "r", 0)
        return "ok"

    connection = sqlite3.connect(":memory:", check_same_thread=False)

    @app.get("/sql/{name}")
    def query(name: str) -> str:
        return str(connection.execute(f"SELECT '{name}'").fetchone()[0])

    @app.get("/bound/{name}")
    def bound(name: str) -> str:
        return str(connection.execute("SELECT ?", (name,)).fetchone()[0])

    def answer(name: str, query: str) -> Any:  # None: the tool is not served
        result = _rpc(client, "tools/call", {"name": name, "arguments": {"query": query}}).get("result", {})
        return result.get("structuredContent")

    with _client(app) as client:
        statuses = {client.get(path).status_code for path in paths}
        reports = answer(TOOL, "security-sinks"), answer("get_runtime_insights", SINK_KIND)
    handle.uninstall_capture()
    connection.close()
    assert statuses <= {200}
    return replace(evaluate([SINK_KIND], *reports)[0], details=())


@pytest.mark.usefixtures("no_early_sqlite")
def test_the_runtime_gate_finds_request_input_in_a_file_path(tmp_path: Path, hook: Hook) -> None:
    result = _gate(tmp_path, hook, f"/read/{SEEDED}", f"/read/{SEEDED[::-1]}")
    assert result == GateResult(SINK_KIND, "VIOLATION", "-", 2, (f"{__name__}:Hook.fire",))


def test_the_runtime_gate_finds_request_input_in_sql_text(tmp_path: Path, hook: Hook) -> None:
    result = _gate(tmp_path, hook, f"/sql/{SEEDED}", f"/sql/{SEEDED[::-1]}")
    assert result.status == "VIOLATION"
    assert result.affected == 2


@pytest.mark.usefixtures("no_early_sqlite")
def test_the_runtime_gate_passes_statements_that_bind_the_request_input(tmp_path: Path, hook: Hook) -> None:
    assert _gate(tmp_path, hook, f"/bound/{SEEDED}", f"/fixed/{SEEDED}") == GateResult(SINK_KIND, "PASS")


@pytest.mark.usefixtures("no_early_sqlite")
@pytest.mark.parametrize(
    ("paths", "options", "reason"),
    [
        ((), {}, "NO_REQUESTS"),
        (("/bound/ab",), {}, "NO_REQUEST_VALUES"),
        ((f"/fixed/{SEEDED}",), {"agent_security_sinks_request_values": False}, "REQUEST_VALUES_OFF"),
        ((f"/fixed/{SEEDED}",), {"agent_sensors": ("processes", "security-sinks")}, "SENSOR_NOT_RECORDING"),
        ((f"/fixed/{SEEDED}",), {"runtime_journal_enabled": False}, "ERROR"),
        ((f"/fixed/{SEEDED}",) * 20, SAMPLED, "PARTIAL_CAPTURE"),
        ((f"/sql/{SEEDED}", f"/fixed/{SEEDED}"), {"sql_trace_enabled": False}, "PARTIAL_CAPTURE"),
        ((f"/fixed/{SEEDED}",), {}, "NO_SINK_CHECKS"),
        ((f"/bound/{SEEDED}",), {"sql_trace_sqlite3_enabled": False}, "PARTIAL_CAPTURE"),
    ],
)
def test_the_runtime_gate_does_not_assess_incomplete_evidence(
    tmp_path: Path, hook: Hook, paths: tuple[str, ...], options: dict[str, Any], reason: str
) -> None:
    assert _gate(tmp_path, hook, *paths, **options) == GateResult(SINK_KIND, "NOT_ASSESSED", reason)
