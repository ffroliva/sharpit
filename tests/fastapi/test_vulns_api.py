"""Vulnerabilities and dismissed-rules endpoints (port of BootUI ``VulnerabilitiesController`` and
``DismissedRulesController`` wiring). The service is seeded through ``ctx.lazy`` with an OSV/EPSS opener that never
opens a socket."""

import asyncio
import io
import json
import logging
import threading
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.advisors.dismissals import FILE_NAME, DismissalStore
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.osv import OsvClient
from sharpit.engine.collectors.vulns.provider import ScanOutcome, ScanRequest
from sharpit.engine.collectors.vulns.service import OPERATION, VulnerabilityService
from sharpit.fastapi.routes import _strict_json_object  # pyright: ignore[reportPrivateUsage]
from state_files import state_files

LOCAL = ("127.0.0.1", 50000)
PKG = Package("widget", "1.0.0", None)
RULE = "V-1::pypi:widget"
ADVISORY = {
    "id": "V-1",
    "database_specific": {"severity": "HIGH"},
    "affected": [{"package": {"ecosystem": "PyPI", "name": "widget"}, "versions": ["1.0.0"]}],
}


class _Response(io.BytesIO):
    status = 200


class Opener:
    """OSV querybatch -> V-1 for every package, V-1 detail, no EPSS data; optionally blocks until ``release``."""

    def __init__(self) -> None:
        self.release: threading.Event | None = None
        self.calls = 0

    def open(self, request: urllib.request.Request, data: Any = None, timeout: float | None = None) -> _Response:
        self.calls += 1
        if request.full_url.endswith("/v1/querybatch"):
            if self.release is not None:
                self.release.wait(2.0)
            count = len(json.loads(request.data)["queries"])  # type: ignore[arg-type]
            return _Response(json.dumps({"results": [{"vulns": [{"id": "V-1"}]}] * count}).encode())
        if request.full_url.endswith("/v1/vulns/V-1"):
            return _Response(json.dumps(ADVISORY).encode())
        return _Response(b'{"data": []}')


def _client(state_dir: Path, opener: Opener | None = None, **options: Any) -> TestClient:
    app = FastAPI()
    handle = install(app, **{"enabled": "ON", "show_banner": False, "state_dir": str(state_dir), **options})
    ctx = handle.context
    fake = opener or Opener()
    service = VulnerabilityService(
        ctx.settings,
        OsvClient("http://osv.test", 2.0, fake),
        EpssClient("http://epss.test", 2.0, fake),
        lambda: [PKG],
        DismissalStore(state_dir),
        ctx.single_flight,
    )
    assert ctx.lazy("vulnerabilities", lambda: service) is service
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)


def test_get_report_not_scanned_without_network(no_side_effects: SideEffectGuard, tmp_state_dir: Path):
    no_side_effects.unblock_network()  # the Windows Proactor loop TestClient starts connects a self-pipe socketpair
    opener = Opener()
    client = _client(tmp_state_dir, opener)
    no_side_effects.installed()
    resp = client.get("/sharpit/api/vulnerabilities")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store, must-revalidate"
    assert resp.json()["scan"]["status"] == "NOT_SCANNED"
    assert opener.calls == 0
    assert not (Path.cwd() / "sharpit-vex.cdx.json").exists()


def test_scan_then_get_returns_cached(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    scanned = client.post("/sharpit/api/vulnerabilities/scan")
    assert scanned.status_code == 200
    assert scanned.json()["scan"]["status"] == "SCANNED"
    assert client.get("/sharpit/api/vulnerabilities").json() == scanned.json()


class _RaisingProvider:
    """A provider whose failure text holds credentials."""

    id = "broken"
    display_name = "Broken SCA"
    enabled = True
    disabled_message = ""
    public_network_default = False

    def scan(self, request: ScanRequest) -> ScanOutcome:
        raise RuntimeError("Auth failed for https://admin:canary-one@sca.internal/api with key canary-two")


# ported: VulnerabilityScanServiceTests.disabledProviderAndRuntimeExceptionsFailClosedWithoutLeakingCredentials
def test_provider_exception_is_an_error_report_without_its_text(
    tmp_state_dir: Path, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
):
    caplog.set_level(logging.DEBUG)
    app = FastAPI()
    ctx = install(app, enabled="ON", show_banner=False, state_dir=str(tmp_state_dir), mcp_enabled="ON").context
    epss = EpssClient("http://epss.test", 2.0, Opener())
    store = DismissalStore(tmp_state_dir)
    service = VulnerabilityService(ctx.settings, _RaisingProvider(), epss, lambda: [PKG], store, ctx.single_flight)
    ctx.lazy("vulnerabilities", lambda: service)
    client = TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)
    scanned = client.post("/sharpit/api/vulnerabilities/scan")
    assert scanned.status_code == 200
    assert scanned.json()["scan"]["status"] == "ERROR"
    assert scanned.json()["scan"]["message"] == "Broken SCA scan failed because of an unexpected provider error."
    assert [dep["artifactId"] for dep in scanned.json()["dependencies"]] == ["widget"]
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_vulnerabilities_report"}}
    surfaces = {
        "scan": scanned,
        "report": client.get("/sharpit/api/vulnerabilities"),
        "cli": client.post("/sharpit/api/cli/tools/vulnerabilities_scan", json={}),
        "mcp": client.post("/sharpit/api/mcp", json=call),
    }
    for name, response in surfaces.items():
        assert "Broken SCA scan failed" in response.text, name
        assert "canary" not in response.text, name
    assert "canary" not in caplog.text
    assert "sharpit vulnerability provider failed (RuntimeError)" in caplog.messages
    assert all(record.exc_info is None for record in caplog.records)
    assert "canary" not in "".join(capfd.readouterr())


def test_metadata_only_does_not_echo_the_provider_setting(tmp_state_dir: Path):
    app = FastAPI()
    options = {"expose_values": "METADATA_ONLY", "vulnerabilities_provider": "pasted-value"}
    install(app, enabled="ON", show_banner=False, state_dir=str(tmp_state_dir), **options)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    surfaces = {
        "report": client.get("/sharpit/api/vulnerabilities"),
        "scan": client.post("/sharpit/api/vulnerabilities/scan"),
        "cli": client.post("/sharpit/api/cli/tools/vulnerabilities_scan", json={}),
    }
    for name, response in surfaces.items():
        assert (
            "Unknown SHARPIT_VULNERABILITIES_PROVIDER. "
            "Supported providers: osv, nexus-iq, dependency-track, snyk." in response.text
        ), name
        assert "pasted-value" not in response.text, name


def test_a_non_string_provider_kwarg_is_not_echoed(tmp_state_dir: Path, caplog: pytest.LogCaptureFixture):
    app = FastAPI()
    options = {"expose_values": "METADATA_ONLY", "vulnerabilities_provider": ["pasted-key"]}
    install(app, enabled="ON", show_banner=False, state_dir=str(tmp_state_dir), **options)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    overview = client.get("/sharpit/api/overview").text

    assert "Ignoring invalid SHARPIT_VULNERABILITIES_PROVIDER value" in caplog.text
    assert "Ignoring invalid SHARPIT_VULNERABILITIES_PROVIDER value" in overview
    assert "pasted-key" not in caplog.text
    assert "pasted-key" not in overview


def test_concurrent_scan_409(tmp_state_dir: Path):
    opener = Opener()
    opener.release = threading.Event()
    client = _client(tmp_state_dir, opener)
    first = threading.Thread(target=client.post, args=("/sharpit/api/vulnerabilities/scan",))
    first.start()
    try:
        for _ in range(200):  # wait until the first scan holds the single-flight lock
            if opener.calls:
                break
            threading.Event().wait(0.01)
        busy = client.post("/sharpit/api/vulnerabilities/scan")
    finally:
        opener.release.set()
        first.join(5.0)
    assert not first.is_alive()
    assert busy.status_code == 409
    assert busy.json() == {
        "error": "sharpit action already in progress",
        "operation": OPERATION,
        "activeOperation": OPERATION,
        "message": f"Operation '{OPERATION}' cannot start while '{OPERATION}' is in progress.",
    }
    assert client.post("/sharpit/api/vulnerabilities/scan").status_code == 200  # lock released


def test_dismiss_and_restore_through_the_api(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    client.post("/sharpit/api/vulnerabilities/scan")
    assert client.get("/sharpit/api/dismissed-rules").json() == {"dismissed": []}
    assert not (tmp_state_dir / FILE_NAME).exists()

    added = client.post(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")
    assert (added.status_code, added.json()) == (200, {"dismissed": [RULE]})
    report = client.get("/sharpit/api/vulnerabilities").json()
    assert report["dependencies"][0]["vulnerabilities"][0]["dismissed"] is True
    assert report["vulnerable"] == 0

    restored = client.delete(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")
    assert (restored.status_code, restored.json()) == (200, {"dismissed": []})
    assert client.get("/sharpit/api/vulnerabilities").json()["vulnerable"] == 1


def test_dismiss_rejects_bad_ids_400(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    client.post(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")
    before = (tmp_state_dir / FILE_NAME).read_bytes()
    for bad in ['V-1"::pypi:widget', "V-1\\x::pypi:widget", "V-1::widget", "V-1::pypi:Widget"]:
        for method in ("POST", "DELETE"):
            resp = client.request(method, f"/sharpit/api/dismissed-rules/{quote(bad, safe='')}")
            assert resp.status_code == 400, (method, bad)
            assert "error" in resp.json()
    # a newline never matches Starlette's ``.*`` path regexes: 404 before any handler runs (store rejects it too)
    newline = quote("V-1\n::pypi:widget", safe="")
    assert client.post(f"/sharpit/api/dismissed-rules/{newline}").status_code == 404
    assert (tmp_state_dir / FILE_NAME).read_bytes() == before


def test_dismissals_global_read_only_403(tmp_state_dir: Path):
    client = _client(tmp_state_dir, read_only=True)
    installed = state_files(tmp_state_dir)  # the identity key, rewritten in place, keeps its name
    assert client.get("/sharpit/api/dismissed-rules").status_code == 200
    for method in ("POST", "DELETE"):
        resp = client.request(method, f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")
        assert resp.status_code == 403
        assert resp.json() == {
            "error": "sharpit panel access denied",
            "panel": "dismissed-rules",
            "reason": "sharpit is read-only via SHARPIT_READ_ONLY=true",
        }
    assert not (tmp_state_dir / FILE_NAME).exists()
    assert state_files(tmp_state_dir) == installed


def test_vulnerabilities_read_only_panel_blocks_scan(tmp_state_dir: Path):
    opener = Opener()
    client = _client(tmp_state_dir, opener, panels={"vulnerabilities": {"read_only": True}})
    installed = state_files(tmp_state_dir)
    assert client.get("/sharpit/api/vulnerabilities").status_code == 200
    resp = client.post("/sharpit/api/vulnerabilities/scan")
    assert resp.status_code == 403
    assert resp.json() == {
        "error": "sharpit panel access denied",
        "panel": "vulnerabilities",
        "reason": "Panel is read-only via SHARPIT_PANELS_VULNERABILITIES_READ_ONLY=true",
    }
    assert opener.calls == 0
    # the owning panel's read-only flag covers its dismissals too (spec §8)
    resp = client.post(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")
    assert resp.status_code == 403
    assert resp.json()["reason"] == "Panel is read-only via SHARPIT_PANELS_VULNERABILITIES_READ_ONLY=true"
    assert state_files(tmp_state_dir) == installed


# ported: VulnerabilityTriageControllerTests.mvcAndWebFluxHonorReadOnlyAndDisabledPanelPolicy
def test_vulnerability_triage_routes_write_and_clear_legacy_dismissal(tmp_state_dir: Path):
    vex_file = tmp_state_dir / "project.vex.json"
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(vex_file))
    assert client.post("/sharpit/api/vulnerabilities/scan").status_code == 200
    client.post(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}")

    response = client.post(
        "/sharpit/api/vulnerabilities/triage",
        json={"key": RULE, "state": "NOT_AFFECTED", "justification": "code_not_reachable"},
    )

    assert response.status_code == 204
    assert response.content == b""
    assert client.get("/sharpit/api/dismissed-rules").json() == {"dismissed": []}
    report = client.get("/sharpit/api/vulnerabilities").json()
    finding = report["dependencies"][0]["vulnerabilities"][0]
    assert finding["triage"] == {
        "state": "NOT_AFFECTED",
        "vexState": "not_affected",
        "justification": "code_not_reachable",
    }
    assert finding["dismissed"] is True
    assert report["vulnerable"] == 0

    response = client.request("DELETE", "/sharpit/api/vulnerabilities/triage", json={"key": RULE})
    assert response.status_code == 204
    assert client.get("/sharpit/api/vulnerabilities").json()["vulnerable"] == 1


def test_clear_triage_removes_legacy_dismissal_directly(tmp_state_dir: Path):
    vex_file = tmp_state_dir / "project.vex.json"
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(vex_file))
    assert client.post("/sharpit/api/vulnerabilities/scan").status_code == 200
    assert client.post(f"/sharpit/api/dismissed-rules/{quote(RULE, safe='')}").status_code == 200
    dismissed_report = client.get("/sharpit/api/vulnerabilities").json()
    assert dismissed_report["vulnerable"] == 0
    assert dismissed_report["dependencies"][0]["vulnerabilities"][0]["dismissed"] is True
    assert dismissed_report["dependencies"][0]["vulnerabilities"][0]["triage"]["state"] == "DISMISSED"

    response = client.request("DELETE", "/sharpit/api/vulnerabilities/triage", json={"key": RULE})

    assert response.status_code == 204
    assert client.get("/sharpit/api/dismissed-rules").json() == {"dismissed": []}
    restored_report = client.get("/sharpit/api/vulnerabilities").json()
    assert restored_report["vulnerable"] == 1
    assert restored_report["dependencies"][0]["vulnerabilities"][0]["dismissed"] is False
    assert restored_report["dependencies"][0]["vulnerabilities"][0]["triage"] is None
    assert not vex_file.exists()


# ported: VulnerabilityTriageControllerTests.mvcRejectsMalformedRequests
@pytest.mark.parametrize(
    "method,body",
    [
        ("POST", b"not json"),
        ("POST", b"[]"),
        ("POST", b'{"key":"V-1::pypi:widget","state":"unknown"}'),
        ("POST", b'{"key":"V-1::pypi:widget","state":"CONFIRMED","state":"FALSE_POSITIVE"}'),
        ("DELETE", b"{}"),
    ],
)
def test_vulnerability_triage_rejects_invalid_bodies(tmp_state_dir: Path, method: str, body: bytes):
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(tmp_state_dir / "vex.json"))

    response = client.request(
        method,
        "/sharpit/api/vulnerabilities/triage",
        content=body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert "error" in response.json()


def test_vulnerability_triage_rejects_a_key_holding_a_lone_surrogate(tmp_state_dir: Path):
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(tmp_state_dir / "vex.json"))
    client = TestClient(client.app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)

    response = client.post(
        "/sharpit/api/vulnerabilities/triage",
        content=rb'{"key":"V-1::pypi:\ud800","state":"CONFIRMED"}',
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400


def test_vulnerability_triage_writes_the_vex_file_off_the_event_loop(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    on_loop: list[bool] = []

    def record(_self: VulnerabilityService, *_args: object) -> None:
        on_loop.append(asyncio._get_running_loop() is not None)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(VulnerabilityService, "set_triage", record)
    monkeypatch.setattr(VulnerabilityService, "clear_triage", record)
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(tmp_state_dir / "vex.json"))

    client.post("/sharpit/api/vulnerabilities/triage", json={"key": RULE, "state": "CONFIRMED"})
    client.request("DELETE", "/sharpit/api/vulnerabilities/triage", json={"key": RULE})

    assert on_loop == [False, False]


# new: sharpit rejects an oversized triage body before parsing it
def test_vulnerability_triage_bounds_request_body_before_parsing(tmp_state_dir: Path):
    client = _client(tmp_state_dir)

    response = client.post(
        "/sharpit/api/vulnerabilities/triage",
        content=b" " * 4097,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json() == {"error": "Request payload exceeds limit"}


def test_vulnerability_triage_requires_json_content_type(tmp_state_dir: Path):
    client = _client(tmp_state_dir)

    response = client.post(
        "/sharpit/api/vulnerabilities/triage",
        content=json.dumps({"key": RULE, "state": "CONFIRMED"}),
        headers={"content-type": "text/plain"},
    )

    assert response.status_code == 415
    assert response.json() == {"error": "Unsupported Media Type"}


def test_vulnerability_triage_validates_key_before_state(tmp_state_dir: Path):
    client = _client(tmp_state_dir)

    response = client.post(
        "/sharpit/api/vulnerabilities/triage",
        json={"key": "invalid", "state": "UNKNOWN"},
    )

    assert response.status_code == 400
    assert response.json() == {"error": "Vulnerability triage key must identify an advisory and package."}


def test_vulnerability_triage_is_refused_by_read_only_panel(tmp_state_dir: Path):
    client = _client(
        tmp_state_dir,
        panels={"vulnerabilities": {"read_only": True}},
        vulnerabilities_vex_file=str(tmp_state_dir / "vex.json"),
    )

    post = client.post("/sharpit/api/vulnerabilities/triage", json={"key": RULE, "state": "CONFIRMED"})
    delete = client.request("DELETE", "/sharpit/api/vulnerabilities/triage", json={"key": RULE})

    assert post.status_code == 403
    assert delete.status_code == 403
    assert not (tmp_state_dir / "vex.json").exists()


def test_vulnerability_triage_does_not_echo_unreadable_file_path(tmp_state_dir: Path):
    vex_file = tmp_state_dir / "private-location" / "vex.json"
    vex_file.parent.mkdir()
    vex_file.write_text("not JSON", encoding="utf-8")
    client = _client(tmp_state_dir, vulnerabilities_vex_file=str(vex_file))

    response = client.post("/sharpit/api/vulnerabilities/triage", json={"key": RULE, "state": "CONFIRMED"})

    assert response.status_code == 409
    assert str(vex_file) not in response.text
    assert "[Errno" not in response.text
    assert vex_file.read_text(encoding="utf-8") == "not JSON"


def test_vulnerability_triage_obeys_global_read_only(tmp_state_dir: Path):
    client = _client(tmp_state_dir, read_only=True, vulnerabilities_vex_file=str(tmp_state_dir / "vex.json"))

    post = client.post("/sharpit/api/vulnerabilities/triage", json={"key": RULE, "state": "CONFIRMED"})
    delete = client.request("DELETE", "/sharpit/api/vulnerabilities/triage", json={"key": RULE})

    assert post.status_code == 403
    assert delete.status_code == 403
    assert post.json()["panel"] == "vulnerabilities"
    assert not (tmp_state_dir / "vex.json").exists()


def test_default_service_never_networks_on_get(no_side_effects: SideEffectGuard, monkeypatch: pytest.MonkeyPatch):
    no_side_effects.unblock_network()  # TestClient needs a socketpair; the opener patch guards HTTP

    def no_http(*_args: object) -> object:
        raise AssertionError("GET must not build an HTTP opener")

    monkeypatch.setattr(urllib.request, "build_opener", no_http)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, state_dir=str(no_side_effects.state_dir))
    no_side_effects.installed()
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    resp = client.get("/sharpit/api/vulnerabilities")
    assert resp.status_code == 200
    body = resp.json()
    assert body["scan"]["status"] == "NOT_SCANNED"
    assert body["total"] > 0
    assert body["dependencies"][0]["source"] == "importlib.metadata"
    assert client.get("/sharpit/api/dismissed-rules").json() == {"dismissed": []}
    assert not (no_side_effects.state_dir / "sharpit.yml").exists()  # the guard checks the whole state dir too


def test_a_triage_body_nested_past_the_parser_limit_is_refused_not_raised():
    # Python 3.12.0 raises RecursionError inside the 4096-byte cap; 100 000 levels does so on every interpreter.
    try:
        parsed, raised = _strict_json_object(b"[" * 100_000), ""
    except RecursionError:
        parsed, raised = None, "RecursionError"

    assert raised == ""
    assert parsed is None
