"""The panels BootUI 2.8.0 retired stay absent from every surface.

# ported: OneXCliCompatibilityTests.everyToolTheLastOneXCliKnowsIsStillServedWithACompatibleSchemaItsActionAndItsStacks
BootUI keeps a deny-list of the tools it removed so that none reappears by accident; each surface of the removed
panels (panel list, REST routes, MCP tools, CLI commands, tool manifest) gets the same check here.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.context import SharpitContext
from sharpit.engine.mcp import McpServer
from sharpit.settings import load_settings

_API = "/sharpit/api"

RETIRED_PANELS = ("github",)
RETIRED_TOOLS = ("get_github_dashboard",)
RETIRED_COMMANDS = ("github",)
RETIRED_ROUTES = (
    ("GET", "/github"),
    ("POST", "/github/refresh"),
)


def _client() -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)


@pytest.mark.parametrize("panel", RETIRED_PANELS)
def test_retired_panel_is_not_listed(panel: str) -> None:
    listed = {item["id"] for item in _client().get(f"{_API}/panels").json()["panels"]}
    assert panel not in listed


@pytest.mark.parametrize(("method", "path"), RETIRED_ROUTES)
def test_retired_route_answers_404(method: str, path: str) -> None:
    response = _client().request(method, f"{_API}{path}", headers={"Origin": "http://localhost"})
    assert response.status_code == 404


def test_retired_tools_are_not_served_over_mcp() -> None:
    settings = load_settings({"enabled": "ON", "show_banner": False, "config_scan": False, "mcp_enabled": "ON"}, {})
    ctx = SharpitContext(settings=settings, activation=None, introspector=None)  # type: ignore[arg-type]
    listed = McpServer(ctx)._dispatch("tools/list", {}, {}, None)["tools"]  # pyright: ignore[reportPrivateUsage]
    assert {tool["name"] for tool in listed}.isdisjoint(RETIRED_TOOLS)


def test_retired_commands_are_not_in_the_cli_listing() -> None:
    tools: list[dict[str, Any]] = _client().get(f"{_API}/cli").json()["tools"]
    assert {tool["name"] for tool in tools}.isdisjoint(RETIRED_TOOLS)
    assert {tool["command"] for tool in tools}.isdisjoint(RETIRED_COMMANDS)


def test_retired_tools_never_reappear_in_the_tool_manifest() -> None:
    manifest = json.loads(resources.files("sharpit.cli").joinpath("tools.json").read_text(encoding="utf-8"))
    names = {tool["name"] for tool in manifest["tools"]}
    panels = {tool["panel"] for tool in manifest["tools"]}
    assert names.isdisjoint(RETIRED_TOOLS)
    assert panels.isdisjoint(RETIRED_PANELS)
