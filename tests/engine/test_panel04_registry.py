from __future__ import annotations

import importlib
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fastapi import FastAPI
from sharpit.engine import panels04
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.context import SharpitContext
from sharpit.engine.panels import PANELS
from sharpit.engine.panels04 import IMPLEMENTED
from sharpit.engine.tools import Tool
from sharpit.fastapi import routes as fastapi_routes
from sharpit.fastapi.introspector import FastApiIntrospector
from sharpit.settings import load_settings

ALL_PANEL_IDS = {
    "data",
    "transactions",
    "postgresql",
    "mysql",
    "traces",
    "security",
    "security-logs",
    "database-advisor",
    "architecture",
    "sqlalchemy-statistics",
    "fastapi-security",
    "fastapi",
    "metrics",
    "startup",
    "profile-diff",
    "scheduled",
    "ai",
    "java-agent",
    "code-inventory",
    "code-paths",
    "side-effects",
    "email",
    "pentesting",
    "cache",
    "dev-services",
    "runtime-insights",
}


def test_all_0_4_panel_ids_remain_registered() -> None:
    assert set(IMPLEMENTED) == ALL_PANEL_IDS
    assert ALL_PANEL_IDS.issubset({panel.id for panel in PANELS})


@pytest.mark.parametrize("implemented", [False, True], ids=["flag-false", "flag-true"])
def test_every_0_4_panel_is_registered_behind_its_flag(monkeypatch: pytest.MonkeyPatch, implemented: bool) -> None:
    # replaces test_0_4_panels_are_registered_but_unimplemented (it read PANEL_IDS, later derived from today's flags)
    for panel_id in ALL_PANEL_IDS:
        monkeypatch.setitem(IMPLEMENTED, panel_id, implemented)
    panels = {panel.id: panel for panel in PANELS if panel.id in ALL_PANEL_IDS}

    assert set(panels) == ALL_PANEL_IDS
    assert {panel.implemented for panel in panels.values()} == {implemented}


def test_tool_module_ids_starts_equal_to_module_panel_ids() -> None:
    assert getattr(panels04, "TOOL_MODULE_IDS", None) == panels04.MODULE_PANEL_IDS


def test_tool_only_module_id_adds_tools_without_importing_route_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_only_id = "database-connection-pools"
    assert tool_only_id not in panels04.MODULE_PANEL_IDS

    fake_tool = Tool(
        "get_pool_probe",
        "Synthetic probe tool.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        tool_only_id,
        False,
        lambda _c, _a: {},
    )
    fake_module = ModuleType("sharpit.engine.tools04.database_connection_pools")
    fake_module.TOOLS = (fake_tool,)  # type: ignore[attr-defined]
    fake_module.COMMANDS = {"get_pool_probe": "db pools probe"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sharpit.engine.tools04.database_connection_pools", fake_module)
    monkeypatch.setattr(panels04, "TOOL_MODULE_IDS", (*panels04.MODULE_PANEL_IDS, tool_only_id), raising=False)

    loaded_tools, loaded_commands = panels04.tool_definitions()
    assert "get_pool_probe" in {tool.name for tool in loaded_tools}
    assert loaded_commands.get("get_pool_probe") == "db pools probe"

    imported: list[str] = []
    real_import = importlib.import_module

    def spy_import(name: str, package: str | None = None) -> Any:
        imported.append(name)
        return real_import(name, package)

    monkeypatch.setattr(fastapi_routes, "import_module", spy_import)
    app = FastAPI()
    ctx = SharpitContext(
        load_settings({"enabled": "ON", "show_banner": False}, {}),
        ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ()),
        FastApiIntrospector(app),
    )
    built = fastapi_routes.build_routes(ctx, app)

    assert len(built) > 0
    assert "sharpit.fastapi.routes.database_connection_pools" not in imported


def test_safety_loader_accepts_tool_only_module_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import safety

    tool_only_id = "database-connection-pools"
    fake_tool = Tool(
        "get_pool_probe",
        "Synthetic probe tool.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        tool_only_id,
        False,
        lambda _c, _a: {},
    )
    fake_module = ModuleType("sharpit.engine.tools04.database_connection_pools")
    fake_module.TOOLS = (fake_tool,)  # type: ignore[attr-defined]
    fake_module.COMMANDS = {"get_pool_probe": "db pools probe"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sharpit.engine.tools04.database_connection_pools", fake_module)
    monkeypatch.setattr(panels04, "TOOL_MODULE_IDS", (*panels04.MODULE_PANEL_IDS, tool_only_id), raising=False)

    pkg_name = f"toolonly_{uuid.uuid4().hex[:8]}"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "test_pool_probe_safety.py").write_text(
        f'PANEL = "{tool_only_id}"\n'
        'GET_ROWS = ["/sharpit/api/database-connection-pools/probe"]\n'
        'TOOL_ARGS = {"get_pool_probe": lambda _h: {}}\n',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    loaded = safety.load(pkg_name)
    assert loaded.invalid == ()
    assert tool_only_id in {lane.panel for lane in loaded.implemented}
    assert "get_pool_probe" in loaded.tool_args
