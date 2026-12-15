import os
from types import SimpleNamespace

import sharpit.engine.collectors.sideeffects.arming as arming
from sharpit.engine.collectors.vulns.vex import CycloneDxVexFile, VulnerabilityTriage
from sharpit.engine.sensors.files import FilesSensor


def test_vex_path_is_excluded_from_the_files_sensor(tmp_path, monkeypatch):
    captured = {}

    def build_lane(_sensors, _journal, _masker, **kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(arming, "build_lane", build_lane)
    vex_file = tmp_path / "project.vex.json"
    context = SimpleNamespace(
        settings=SimpleNamespace(
            agent_sensors=("files",),
            state_dir=str(tmp_path / "state"),
            vulnerabilities_vex_file=str(vex_file),
            agent_security_sinks_request_values=False,
        ),
        masker=SimpleNamespace(mask_path=lambda value: value),
        capture=SimpleNamespace(sensors=None),
        context_id="test",
    )

    arming.arm_sensors(context, object())

    assert captured["own"] == (str(tmp_path / "state"), str(vex_file))


def test_the_temporary_file_a_triage_save_writes_is_not_an_application_side_effect(tmp_path, monkeypatch):
    moves: list[tuple[str, str]] = []
    replace = os.replace

    def spy(source, target):
        moves.append((str(source), str(target)))
        replace(source, target)

    monkeypatch.setattr(os, "replace", spy)
    vex_file = tmp_path / "project.vex.json"
    CycloneDxVexFile(vex_file).set("CVE-2026-0001::pypi:requests", VulnerabilityTriage("CONFIRMED"))
    [(temporary, target)] = moves
    sensor = FilesSensor(own=(str(vex_file),), cwd=str(tmp_path))
    flags = os.O_WRONLY | os.O_CREAT

    assert not sensor.record("open", (temporary, "w", flags))
    assert not sensor.record("os.rename", (temporary, target, -1, -1))
    # the application's own file beside it is still recorded
    assert sensor.record("open", (str(vex_file) + ".bak", "w", flags))
