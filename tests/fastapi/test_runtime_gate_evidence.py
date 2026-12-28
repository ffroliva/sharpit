"""The runtime gate judges what a running application really reports, read through its two tools."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.sensors import audit
from sharpit.engine.testsession import runtime_gate as gate

LOCAL = ("127.0.0.1", 50000)
KIND = "request-input-in-sink"
SENSORS = ("processes", "files", "security-sinks")
VALUE = "cnry7Q4x"
SAMPLED = {
    "runtime_journal_sampling_enabled": True,
    "runtime_journal_sampling_threshold_per_second": 1,
    "runtime_journal_sampling_target_per_second": 1,
    "runtime_journal_sampling_per_route_floor_per_second": 1,
}


class Hook:
    def __init__(self) -> None:
        self.hooks: list[Any] = []

    def __call__(self, hook: Any) -> None:
        self.hooks.append(hook)

    def opens(self, path: str) -> None:
        for hook in self.hooks:
            hook("open", (path, "r", 0))


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hook]:
    recorder = Hook()
    monkeypatch.setattr(audit.hub, "_add_hook", recorder)
    monkeypatch.setattr(audit.hub, "_installed", False)
    yield recorder
    audit.hub.release()


def _result(tmp_path: Path, hook: Hook, *paths: str, **options: Any) -> gate.GateResult:
    app = FastAPI()
    settings: dict[str, Any] = {"agent_sensors": SENSORS, "agent_security_sinks_request_values": True, **options}
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        mcp_enabled="ON",
        state_dir=str(tmp_path / "state"),
        **settings,
    )

    @app.get("/file/{name}")
    def open_named(name: str) -> str:
        hook.opens(f"reports/{name}.csv")
        return "ok"

    @app.get("/fixed/{name}")
    def open_fixed(name: str) -> str:
        hook.opens("reports/monthly-summary.csv")
        return "ok"

    @app.get("/plain/{name}")
    def plain(name: str) -> str:
        return "ok"

    def tool(client: TestClient, name: str, query: str) -> Any:
        params = {"name": name, "arguments": {"query": query}}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        answer = client.post("/sharpit/api/mcp", json=body).json()
        return answer.get("result", {}).get("structuredContent")  # None: the tool is not served

    try:
        with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
            for path in paths:
                assert client.get(path).status_code == 200
            reports = tool(client, "get_side_effects", "security-sinks"), tool(client, "get_runtime_insights", KIND)
            return gate.evaluate([KIND], *reports)[0]
    finally:
        handle.uninstall_capture()


def test_request_input_in_a_file_path_is_a_violation_where_the_file_is_opened(tmp_path: Path, hook: Hook) -> None:
    result = _result(tmp_path, hook, f"/file/{VALUE}", f"/file/{VALUE[::-1]}")
    assert result == gate.GateResult(KIND, "VIOLATION", "-", 2, (f"{__name__}:Hook.opens",))


def test_a_sink_that_no_request_input_reached_passes(tmp_path: Path, hook: Hook) -> None:
    assert _result(tmp_path, hook, f"/fixed/{VALUE}") == gate.GateResult(KIND, "PASS")


@pytest.mark.parametrize(
    ("paths", "options", "reason"),
    [
        ((), {}, "NO_REQUESTS"),
        ((f"/plain/{VALUE}",), {}, "NO_REQUEST_VALUES"),
        ((f"/fixed/{VALUE}",), {"agent_security_sinks_request_values": False}, "REQUEST_VALUES_OFF"),
        ((f"/fixed/{VALUE}",), {"agent_sensors": ("processes", "security-sinks")}, "SENSOR_NOT_RECORDING"),
        ((f"/fixed/{VALUE}",), {"runtime_journal_enabled": False}, "ERROR"),
        ((f"/fixed/{VALUE}",) * 20, SAMPLED, "PARTIAL_CAPTURE"),
    ],
)
def test_a_session_without_complete_evidence_is_not_assessed(
    tmp_path: Path, hook: Hook, paths: tuple[str, ...], options: dict[str, Any], reason: str
) -> None:
    assert _result(tmp_path, hook, *paths, **options) == gate.GateResult(KIND, "NOT_ASSESSED", reason)
