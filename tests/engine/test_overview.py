import platform
import re
import sys
import time

import pytest

from conftest import golden
from sharpit import __version__
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.overview import overview_dto
from sharpit.engine.context import SharpitContext
from sharpit.engine.panels import panels_report
from sharpit.engine.spi import AppInfo, ProviderInfo, RouteInfo
from sharpit.settings import SharpitSettings, load_settings

ACTIVATION = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())


class FakeIntrospector:
    def __init__(self, info: AppInfo) -> None:
        self.info = info

    def app_info(self) -> AppInfo:
        return self.info

    def routes(self) -> list[RouteInfo]:
        return []

    def providers(self) -> list[ProviderInfo]:
        return []


PETCLINIC = AppInfo("petclinic", "FastAPI", "0.115.0", "/docs")


def _ctx(info: AppInfo = PETCLINIC) -> SharpitContext:
    return SharpitContext(SharpitSettings(), ACTIVATION, FakeIntrospector(info), profiles=("dev",))


def test_overview_every_key_and_values():
    ctx = _ctx()
    ctx.startup_time_ms = 42
    dto = overview_dto(ctx, {"server": ("127.0.0.1", 8000), "app_root_path": "/host", "root_path": "/host/sharpit"})
    assert set(dto) == {
        *golden("overview"),
        "run",
        "securityAdvisorStatus",
        "securityAdvisorReason",
        "sharpitVersion",
        "pythonVersion",
        "pythonImplementation",
    }  # BootUI 2.2.0 OverviewDto adds run (drift contract §2.2); sharpit 0.13.0 adds securityAdvisor* and Python names
    assert dto == {
        "bootUiVersion": __version__,
        "sharpitVersion": __version__,
        "applicationName": "petclinic",
        "frameworkName": "FastAPI",
        "frameworkVersion": "0.115.0",
        "javaVersion": platform.python_version(),
        "pythonVersion": platform.python_version(),
        "javaVendor": dto["javaVendor"],
        "pythonImplementation": dto["javaVendor"],
        "activeProfiles": ["dev"],
        "defaultProfiles": [],
        "webApplicationType": "ASGI",
        "serverPort": 8000,
        "managementPort": None,
        "contextPath": "/host",
        "startupTimeMillis": 42,
        "activation": ACTIVATION.to_dto(),
        "openApiUrl": "/docs",
        "securityAdvisorStatus": "AVAILABLE",
        "securityAdvisorReason": None,
        "run": dto["run"],
    }
    assert dto["javaVendor"].startswith(platform.python_implementation())


def test_overview_unknowns_are_null():
    dto = overview_dto(_ctx(AppInfo(None, "FastAPI", None, None)), {})
    assert dto["applicationName"] == "application"
    assert dto["serverPort"] is None
    assert dto["contextPath"] is None
    assert dto["startupTimeMillis"] is None
    assert dto["frameworkVersion"] is None
    assert dto["openApiUrl"] is None


def test_lazy_is_memoised():
    ctx = _ctx()
    calls: list[int] = []

    def factory() -> int:
        calls.append(1)
        return len(calls)

    assert ctx.lazy("k", factory) == 1
    assert ctx.lazy("k", factory) == 1
    assert calls == [1]


HEX8 = re.compile(r"[0-9a-f]{8}")
HEX32 = re.compile(r"[0-9a-f]{32}")


# ported: CorrelationIdentityTests.runsHaveDistinctIdsAndIncreasingOrdinals
# BootUI 2.6.0 OverviewDto.run / ApplicationRunDto (RunIdentity.java: runId is 32 hex, instanceId stays 8 hex);
# the Scorecard title is pinned in test_panels
def test_overview_emits_run_metadata_and_scorecard_panel_title():
    before = int(time.time() * 1000)
    first, second = overview_dto(_ctx(), {})["run"], overview_dto(_ctx(), {})["run"]
    assert set(first) == {"instanceId", "runId", "ordinal", "startedAt"}
    assert HEX8.fullmatch(first["instanceId"])
    assert second["instanceId"] == first["instanceId"]  # one Python process is one instance
    assert HEX32.fullmatch(first["runId"])
    assert HEX32.fullmatch(second["runId"])
    assert second["runId"] != first["runId"]
    assert first["ordinal"] >= 1
    assert second["ordinal"] == first["ordinal"] + 1
    assert first["startedAt"] >= before
    assert first["startedAt"] <= int(time.time() * 1000)
    assert titles_by_id()["overview"] == "Scorecard"


def titles_by_id() -> dict[str, str]:
    return {panel["id"]: panel["title"] for panel in panels_report(True, {}, {})["panels"]}


def test_overview_golden_parity():
    from golden import ROOT, assert_parity

    if not any(
        (ROOT / "overview").glob("*.json")
    ):  # shortcut: G0a writes the 2.2.0 capture; until then, nothing to compare
        pytest.skip("no BootUI 2.2.0 overview fixture yet (G0a)")
    assert_parity("overview", "default", overview_dto(_ctx(), {"server": ("127.0.0.1", 8000)}))


def test_overview_reports_security_advisor_not_scanned_for_non_fastapi() -> None:
    dto = overview_dto(_ctx(AppInfo(None, "Starlette", "0.46.0", None)), {})
    assert dto.get("securityAdvisorStatus") == "NOT_SCANNED"
    assert dto.get("securityAdvisorReason") == (
        "No FastAPI application was found to inspect. A Security scan checks local static analyzer declarations only."
    )


def test_overview_reports_security_advisor_disabled_when_panel_disabled() -> None:
    settings = load_settings({"panels": {"security": {"enabled": False}}}, {})
    ctx = SharpitContext(settings, ACTIVATION, FakeIntrospector(PETCLINIC), profiles=("dev",))
    dto = overview_dto(ctx, {})
    assert dto.get("securityAdvisorStatus") == "DISABLED"
    assert dto.get("securityAdvisorReason") == "Panel is disabled via SHARPIT_PANELS_SECURITY_ENABLED=false"


def test_overview_python_named_fields_are_always_emitted_and_equal_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dto = overview_dto(_ctx(AppInfo(None, "Starlette", None, None)), {})
    assert "sharpitVersion" in dto
    assert "pythonVersion" in dto
    assert "pythonImplementation" in dto
    assert dto["sharpitVersion"] == dto["bootUiVersion"]
    assert dto["sharpitVersion"] == __version__
    assert dto["pythonVersion"] == dto["javaVersion"]
    assert dto["pythonVersion"] == platform.python_version()
    assert dto["pythonImplementation"] == dto["javaVendor"]

    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    free_threaded = overview_dto(_ctx(), {})
    assert free_threaded["pythonImplementation"] == f"{platform.python_implementation()} (free-threaded)"
    assert free_threaded["pythonImplementation"] == free_threaded["javaVendor"]
