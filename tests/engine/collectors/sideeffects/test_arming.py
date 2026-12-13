from types import SimpleNamespace

import sharpit.engine.collectors.sideeffects.arming as arming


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
