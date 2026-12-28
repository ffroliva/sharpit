from __future__ import annotations

from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install


def test_side_effects_rest_uses_the_service_when_a_ringed_sensor_is_configured(recorded_audit_hook: object) -> None:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, agent_sensors=("files",))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        report = client.get("/sharpit/api/side-effects").json()
        page = client.get("/sharpit/api/side-effects/sensor?sensor=files").json()
    assert report["available"] is True
    assert next(item for item in report["sensors"] if item["id"] == "files")["state"] == "recording"
    assert page["available"] is True
    assert list(page) == [
        "available",
        "unavailableReason",
        "sensor",
        "rows",
        "page",
        "limitations",
        "requestsNotSampled",
    ]


def test_panels_list_side_effects_available_while_a_sensor_lane_is_armed(recorded_audit_hook: object) -> None:
    # QuarkusPanelAvailability.sideEffectsUnavailableReason: the panel is available once the side-effects service is
    # armed for the run (issue #359: the panel list kept the no-agent reason while the sensors recorded)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, agent_sensors=("files",))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        panels = {p["id"]: p for p in client.get("/sharpit/api/panels").json()["panels"]}
    assert panels["side-effects"]["available"] is True
    assert panels["side-effects"]["unavailableReason"] is None
    assert panels["code-inventory"]["available"] is False
    assert panels["code-paths"]["available"] is False
