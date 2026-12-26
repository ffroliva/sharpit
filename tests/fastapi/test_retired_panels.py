"""The panels BootUI 2.8.0 retired stay absent from every surface.

# ported: OneXCliCompatibilityTests.everyToolTheLastOneXCliKnowsIsStillServedWithACompatibleSchemaItsActionAndItsStacks
BootUI keeps a deny-list of the tools it removed so that none reappears by accident; each surface of the removed
panels (panel list, REST routes, MCP tools, CLI commands, tool manifest) gets the same check here.
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.context import SharpitContext
from sharpit.engine.mcp import McpServer
from sharpit.fastapi.adapter import SharpitMount
from sharpit.settings import load_settings

_API = "/sharpit/api"

RETIRED_PANELS = ("github", "copilot", "claude-code")
RETIRED_TOOLS = ("get_github_dashboard", "get_copilot_sessions", "get_claude_code_sessions")
RETIRED_COMMANDS = ("github", "sessions copilot", "sessions claude")
_SESSION_ROUTES = (
    "/sessions",
    "/dashboard",
    "/sessions/s1",
    "/sessions/s1/events",
    "/sessions/s1/events/e1/raw",
    "/stream",
)
RETIRED_ROUTES = (
    ("GET", "/github"),
    ("POST", "/github/refresh"),
    *(("GET", f"/{panel}{route}") for panel in ("copilot", "claude-code") for route in _SESSION_ROUTES),
)


def _opted_in(tmp_path: Path) -> dict[str, Any]:
    """The 0.12.0 options that turned the agent-session panels on over an existing directory."""
    options: dict[str, Any] = {}
    for name in ("copilot", "claude_code"):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        options[f"{name}_enabled"] = "ON"
        options[f"{name}_session_state_dir"] = str(directory)
    return options


def _client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, **_opted_in(tmp_path))
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)


@pytest.mark.parametrize("panel", RETIRED_PANELS)
def test_retired_panel_is_not_listed(panel: str, tmp_path: Path) -> None:
    listed = {item["id"] for item in _client(tmp_path).get(f"{_API}/panels").json()["panels"]}
    assert panel not in listed


@pytest.mark.parametrize(("method", "path"), RETIRED_ROUTES)
def test_retired_route_answers_404(method: str, path: str, tmp_path: Path) -> None:
    response = _client(tmp_path).request(method, f"{_API}{path}", headers={"Origin": "http://localhost"})
    assert response.status_code == 404


def test_no_api_route_template_belongs_to_a_retired_panel(tmp_path: Path) -> None:
    # An unknown session already answers 404, so the request checks above cannot tell that a session route is gone.
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, **_opted_in(tmp_path))
    mount = next(route for route in app.router.routes if isinstance(route, SharpitMount))
    templates = [getattr(route, "path", "") for route in mount.routes]
    assert "/api/panels" in templates
    prefixes = tuple(f"/api/{panel}" for panel in RETIRED_PANELS)
    assert [template for template in templates if template.startswith(prefixes)] == []


def test_retired_tools_are_not_served_over_mcp(tmp_path: Path) -> None:
    options = {"enabled": "ON", "show_banner": False, "config_scan": False, "mcp_enabled": "ON", **_opted_in(tmp_path)}
    settings = load_settings(options, {})
    ctx = SharpitContext(settings=settings, activation=None, introspector=None)  # type: ignore[arg-type]
    listed = McpServer(ctx)._dispatch("tools/list", {}, {}, None)["tools"]  # pyright: ignore[reportPrivateUsage]
    assert {tool["name"] for tool in listed}.isdisjoint(RETIRED_TOOLS)


def test_retired_commands_are_not_in_the_cli_listing(tmp_path: Path) -> None:
    tools: list[dict[str, Any]] = _client(tmp_path).get(f"{_API}/cli").json()["tools"]
    assert {tool["name"] for tool in tools}.isdisjoint(RETIRED_TOOLS)
    assert {tool["command"] for tool in tools}.isdisjoint(RETIRED_COMMANDS)


def test_retired_tools_never_reappear_in_the_tool_manifest() -> None:
    manifest = json.loads(resources.files("sharpit.cli").joinpath("tools.json").read_text(encoding="utf-8"))
    names = {tool["name"] for tool in manifest["tools"]}
    panels = {tool["panel"] for tool in manifest["tools"]}
    assert names.isdisjoint(RETIRED_TOOLS)
    assert panels.isdisjoint(RETIRED_PANELS)
