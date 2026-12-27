"""OWASP Dependency-Track BOM upload and project auto-create (BootUI ``DependencyTrackVulnerabilityProviderTests``).

Every end-to-end case starts from ``SHARPIT_*`` values and ends at the rendered report against a loopback server.
"""

from __future__ import annotations

import base64
import json
import secrets
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import sharpit.engine.tools as tools
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.context import SharpitContext
from sharpit.settings import load_settings
from vulns.loopback import Answer, Serve, Server, reply

PREFIX = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
UUID = "38640b33-4ba9-4733-bdab-cbfc40c6f8aa"
UPLOAD_TOKEN = "99999999-9999-9999-9999-999999999999"
NAME = "OWASP Dependency-Track"
LIB = Package("lib", "1.0.0", None)


@pytest.fixture
def api_key() -> str:
    return secrets.token_hex(24)


def _json_reply(body: object, status: int = 200, **headers: str) -> Answer:
    return reply(json.dumps(body).encode("utf-8"), status, **headers)


def _service(
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    packages: tuple[Package, ...] = (LIB,),
    **environ: str,
) -> VulnerabilityService:
    monkeypatch.setattr(tools, "inventory", lambda: list(packages))
    values = {"SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track", **environ}
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    settings = load_settings({"state_dir": str(state_dir)}, values)
    return tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))


def _scan(
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
    server: Server,
    *packages: Package,
    limits: dict[str, str] | None = None,
    **settings: str,
) -> dict[str, Any]:
    values = {"BASE_URI": server.base_uri, "API_KEY": api_key, "PROJECT_UUID": UUID, **settings}
    environ = {PREFIX + name: value for name, value in values.items()}
    limited = {"SHARPIT_VULNERABILITIES_" + name: value for name, value in (limits or {}).items()}
    return _service(state_dir, monkeypatch, packages or (LIB,), **environ, **limited).scan()


def _request_paths(server: Server) -> list[tuple[str, str]]:
    return [(method, urlsplit(path).path) for method, path, _headers, _body in server.requests]


# ported: DependencyTrackVulnerabilityProviderTests.uploadsCycloneDxBomAndPollsWithLegacyFallbackOnDependencyTrack4
def test_uploads_cyclonedx_bom_and_polls_with_legacy_fallback_on_dependency_track_4(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    uploaded: list[bytes] = []
    legacy_polls = 0

    def handler(req: BaseHTTPRequestHandler) -> None:
        nonlocal legacy_polls
        path = urlsplit(req.path).path
        if req.command == "PUT" and path == "/api/v1/bom":
            uploaded.append(getattr(req, "sent", b""))
            _json_reply({"token": UPLOAD_TOKEN})(req)
            return
        if path == f"/api/v1/event/token/{UPLOAD_TOKEN}":
            reply(b"Not Found", 404)(req)
            return
        if path == f"/api/v1/bom/token/{UPLOAD_TOKEN}":
            legacy_polls += 1
            _json_reply({"processing": legacy_polls == 1})(req)
            return
        if path == f"/api/v1/component/project/{UUID}":
            _json_reply([{"purl": "pkg:pypi/lib@1.0.0"}], X_Total_Count="1")(req)
            return
        if path == f"/api/v1/finding/project/{UUID}":
            _json_reply([], X_Total_Count="0")(req)
            return
        _ = parse_qs(urlsplit(req.path).query)
        reply(b"{}", 404)(req)

    server = serve(handler)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")

    assert report["scan"]["status"] == "SCANNED"
    assert len(uploaded) == 1
    assert legacy_polls == 2
    assert _request_paths(server) == [
        ("PUT", "/api/v1/bom"),
        ("GET", f"/api/v1/event/token/{UPLOAD_TOKEN}"),
        ("GET", f"/api/v1/bom/token/{UPLOAD_TOKEN}"),
        ("GET", f"/api/v1/bom/token/{UPLOAD_TOKEN}"),
        ("GET", f"/api/v1/component/project/{UUID}"),
        ("GET", f"/api/v1/finding/project/{UUID}"),
    ]
    assert {headers.get("x-api-key") for _m, _p, headers, _b in server.requests} == {api_key}
    parsed_submit = json.loads(uploaded[0].decode("utf-8"))
    assert parsed_submit["project"] == UUID
    assert "autoCreate" not in parsed_submit
    decoded_bom = base64.b64decode(parsed_submit["bom"]).decode("utf-8")
    bom = json.loads(decoded_bom)
    assert bom["bomFormat"] == "CycloneDX"
    assert bom["specVersion"] == "1.5"
    assert bom["version"] == 1
    assert bom["components"] == [
        {
            "type": "library",
            "bom-ref": "pkg:pypi/lib@1.0.0",
            "name": "lib",
            "version": "1.0.0",
            "purl": "pkg:pypi/lib@1.0.0",
        }
    ]
