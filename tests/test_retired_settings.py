"""Settings and panel ids that BootUI 2.8.0 retired with the Copilot, Claude Code and GitHub panels.

A host that still passes one keeps starting: the value is ignored and a warning names it. Every other unknown setting or
panel id keeps raising, so a typo is still caught.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from sharpit.settings import PanelSettings, load_settings

_BOOTUI = Path(__file__).parent / "fixtures" / "bootui"
_RETIRED_PANELS = ("copilot", "claude-code", "github")


def _properties(version: str) -> set[str]:
    document = json.loads((_BOOTUI / version / "properties.json").read_text(encoding="utf-8"))
    return {item["name"] for item in document["properties"]}


def _field(property_name: str) -> str:
    return re.sub(r"[.-]", "_", property_name.removeprefix("bootui."))


RETIRED_SETTINGS = sorted(_field(name) for name in _properties("2.7.0") - _properties("2.8.0"))


def _warning(name: str) -> str:
    return f"{name} was removed in 0.13.0 and is ignored"


def test_the_retired_settings_are_the_twenty_three_properties_bootui_2_8_0_removed() -> None:
    assert len(RETIRED_SETTINGS) == 23
    assert {name.split("_")[0] for name in RETIRED_SETTINGS} == {"copilot", "claude", "github"}


def _load(kwargs: dict[str, Any]) -> tuple[Any, Exception | None]:
    try:
        return load_settings(kwargs, {}), None
    except (TypeError, ValueError) as error:
        return None, error


@pytest.mark.parametrize("name", RETIRED_SETTINGS)
def test_a_retired_setting_passed_as_a_keyword_is_accepted_with_a_warning(name: str) -> None:
    settings, error = _load({name: "OFF"})
    assert error is None
    assert _warning(name) in settings.warnings


@pytest.mark.parametrize("name", RETIRED_SETTINGS)
def test_a_retired_setting_is_not_stored(name: str) -> None:
    settings, error = _load({name: "OFF"})
    assert error is None
    assert not hasattr(settings, name)


@pytest.mark.parametrize("panel", _RETIRED_PANELS)
@pytest.mark.parametrize("flags", [{"enabled": False}, PanelSettings(enabled=False, read_only=True)])
def test_a_retired_panel_id_is_accepted_with_a_warning(panel: str, flags: Any) -> None:
    settings, error = _load({"panels": {panel: flags}})
    assert error is None
    assert _warning(panel) in settings.warnings


@pytest.mark.parametrize("panel", _RETIRED_PANELS)
def test_a_retired_panel_id_is_not_stored(panel: str) -> None:
    settings, error = _load({"panels": {panel: {"enabled": False}}})
    assert error is None
    assert panel not in settings.panels


def test_a_retired_panel_next_to_a_live_one_leaves_the_live_one_applied() -> None:
    settings, error = _load({"panels": {"github": {"enabled": False}, "config": {"enabled": False}}})
    assert error is None
    assert settings.panels["config"].enabled is False


def test_an_unknown_setting_still_raises() -> None:
    _, error = _load({"github_typo": True})
    assert isinstance(error, TypeError)


def test_an_unknown_panel_still_raises() -> None:
    _, error = _load({"panels": {"not-a-panel": {"enabled": False}}})
    assert isinstance(error, ValueError)


@pytest.mark.parametrize("panel", _RETIRED_PANELS)
@pytest.mark.parametrize("suffix", ("ENABLED", "READ_ONLY"))
def test_a_retired_panel_env_var_is_accepted_with_a_warning(panel: str, suffix: str) -> None:
    env_name = f"SHARPIT_PANELS_{panel.upper().replace('-', '_')}_{suffix}"
    settings = load_settings({}, {env_name: "false"})
    assert panel not in settings.panels
    assert _warning(env_name) in settings.warnings


@pytest.mark.parametrize("name", RETIRED_SETTINGS)
def test_a_retired_setting_env_var_is_accepted_with_a_warning(name: str) -> None:
    env_name = f"SHARPIT_{name.upper()}"
    settings = load_settings({}, {env_name: "OFF"})
    assert not hasattr(settings, name)
    assert _warning(env_name) in settings.warnings


def test_a_blank_retired_env_var_is_treated_as_unset() -> None:
    settings = load_settings({}, {"SHARPIT_GITHUB_API_ENABLED": "   ", "SHARPIT_PANELS_GITHUB_ENABLED": ""})
    assert settings.warnings == ()
