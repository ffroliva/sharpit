"""OWASP Dependency-Track BOM upload and project auto-create (BootUI ``DependencyTrackVulnerabilityProviderTests``).

Every end-to-end case starts from ``SHARPIT_*`` values and ends at the rendered report against a loopback server.
"""

from __future__ import annotations

import base64
import json
import secrets
from http.server import BaseHTTPRequestHandler
from importlib.metadata import distributions
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import sharpit.engine.collectors.vulns.inventory as inventory_mod
import sharpit.engine.tools as tools
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.vulns.component_bom import cyclonedx_bom
from sharpit.engine.collectors.vulns.dependency_track import create_dependency_track
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider import ScanRequest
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


def _dist_info(root: Path, folder: str, content: bytes) -> None:
    info = root / folder
    info.mkdir()
    (info / "METADATA").write_bytes(content)


def _upload_server(
    serve: Serve,
    *,
    components: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
    uploaded: list[bytes] | None = None,
) -> Server:
    comps = components if components is not None else [{"purl": "pkg:pypi/lib@1.0.0"}]
    fnds = findings if findings is not None else []

    def handler(req: BaseHTTPRequestHandler) -> None:
        path = urlsplit(req.path).path
        if req.command == "PUT" and path == "/api/v1/bom":
            if uploaded is not None:
                uploaded.append(getattr(req, "sent", b""))
            _json_reply({"token": UPLOAD_TOKEN})(req)
            return
        if path == f"/api/v1/event/token/{UPLOAD_TOKEN}":
            _json_reply({"processing": False})(req)
            return
        if path == f"/api/v1/component/project/{UUID}":
            _json_reply(comps, X_Total_Count=str(len(comps)))(req)
            return
        if path == f"/api/v1/finding/project/{UUID}":
            _json_reply(fnds, X_Total_Count=str(len(fnds)))(req)
            return
        reply(b"{}", 404)(req)

    return serve(handler)


def test_bom_upload_sends_whole_inventory_not_max_packages_slice(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    uploaded: list[bytes] = []
    pkgs = tuple(Package(f"pkg-{n}", "1.0.0", None) for n in range(4))
    comps = [{"purl": f"pkg:pypi/pkg-{n}@1.0.0"} for n in range(4)]
    server = _upload_server(serve, components=comps, uploaded=uploaded)

    report = _scan(
        tmp_state_dir,
        monkeypatch,
        api_key,
        server,
        *pkgs,
        limits={"MAX_PACKAGES": "2"},
        UPLOAD_BOM="true",
    )

    assert len(uploaded) == 1
    bom = json.loads(base64.b64decode(json.loads(uploaded[0])["bom"]).decode("utf-8"))
    assert [c["name"] for c in bom["components"]] == ["pkg-0", "pkg-1", "pkg-2", "pkg-3"]
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["packagesScanned"] == 2
    assert report["scan"]["packagesSkipped"] == 2


def test_unreadable_distribution_refuses_bom_upload_and_continues_reading(
    serve: Serve, tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    _dist_info(site, "lib-1.0.0.dist-info", b"Metadata-Version: 2.1\nName: lib\nVersion: 1.0.0\n")
    _dist_info(site, "broken-0.0.dist-info", b"Metadata-Version: 2.1\nName: broken\n")  # missing Version
    monkeypatch.setattr(inventory_mod, "distributions", lambda: distributions(path=[str(site)]))

    uploaded: list[bytes] = []
    finding = {
        "component": {"purl": "pkg:pypi/lib@1.0.0"},
        "vulnerability": {"vulnId": "CVE-2026-0100", "severity": "HIGH"},
        "analysis": {"isSuppressed": False},
    }
    server = _upload_server(serve, components=[{"purl": "pkg:pypi/lib@1.0.0"}], findings=[finding], uploaded=uploaded)
    environ = {
        "SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track",
        PREFIX + "BASE_URI": server.base_uri,
        PREFIX + "API_KEY": api_key,
        PREFIX + "PROJECT_UUID": UUID,
        PREFIX + "UPLOAD_BOM": "true",
    }
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    settings = load_settings({"state_dir": str(tmp_state_dir)}, environ)
    svc = tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))

    report = svc.scan()

    assert uploaded == []
    assert ("PUT", "/api/v1/bom") not in _request_paths(server)
    assert ("GET", f"/api/v1/component/project/{UUID}") in _request_paths(server)
    assert ("GET", f"/api/v1/finding/project/{UUID}") in _request_paths(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert "refused" in report["scan"]["message"]
    assert "replaces the project's component list" in report["scan"]["message"]
    assert [v["id"] for v in report["dependencies"][0]["vulnerabilities"]] == ["CVE-2026-0100"]


def test_empty_inventory_with_unreadable_distribution_never_uploads_and_is_partial(
    serve: Serve, tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    _dist_info(site, "broken-0.0.dist-info", b"Metadata-Version: 2.1\nName: broken\n")
    monkeypatch.setattr(inventory_mod, "distributions", lambda: distributions(path=[str(site)]))

    server = _upload_server(serve)
    environ = {
        "SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track",
        PREFIX + "BASE_URI": server.base_uri,
        PREFIX + "API_KEY": api_key,
        PREFIX + "PROJECT_UUID": UUID,
        PREFIX + "UPLOAD_BOM": "true",
    }
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    settings = load_settings({"state_dir": str(tmp_state_dir)}, environ)
    svc = tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))

    report = svc.scan()

    assert server.requests == []
    assert report["scan"]["status"] == "PARTIAL"
    assert "could not be read" in report["scan"]["message"]


def test_empty_inventory_never_uploads_bom(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    environ = {
        "SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track",
        PREFIX + "BASE_URI": server.base_uri,
        PREFIX + "API_KEY": api_key,
        PREFIX + "PROJECT_UUID": UUID,
        PREFIX + "UPLOAD_BOM": "true",
    }
    svc = _service(tmp_state_dir, monkeypatch, (), **environ)
    assert svc.scan()["scan"]["status"] == "SCANNED"
    assert server.requests == []

    # Direct provider call with an empty inventory also refuses upload
    settings = load_settings({}, environ)
    outcome = create_dependency_track(settings).scan(ScanRequest(dependencies=[], candidates=[]))
    assert ("PUT", "/api/v1/bom") not in _request_paths(server)
    assert outcome.status == "PARTIAL"
    assert "empty" in outcome.message


def test_cut_scan_request_refuses_upload_and_continues_reading(serve: Serve, api_key: str) -> None:
    server = _upload_server(serve, components=[{"purl": "pkg:pypi/lib@1.0.0"}])
    settings = load_settings(
        {},
        {
            PREFIX + "BASE_URI": server.base_uri,
            PREFIX + "API_KEY": api_key,
            PREFIX + "PROJECT_UUID": UUID,
            PREFIX + "UPLOAD_BOM": "true",
        },
    )
    provider = create_dependency_track(settings)
    other = Package("other", "2.0.0", None)
    outcome = provider.scan(ScanRequest(dependencies=[LIB], candidates=[LIB, other]))

    assert ("PUT", "/api/v1/bom") not in _request_paths(server)
    assert ("GET", f"/api/v1/component/project/{UUID}") in _request_paths(server)
    assert outcome.status == "PARTIAL"
    assert "refused" in outcome.message


def test_bom_holds_name_version_and_purl_only_without_paths_env_user_or_direct_url(
    serve: Serve, tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    user_canary = "canary_user_" + secrets.token_hex(6)
    url_canary = f"https://privuser:privpass@private.corp.example/wheels/priv_{secrets.token_hex(4)}.whl"
    env_canary = "env_canary_" + secrets.token_hex(6)
    site = tmp_path / f"home_{user_canary}" / "site"
    site.mkdir(parents=True)
    info = site / "private_pkg-2.1.0+cu121.dist-info"
    info.mkdir()
    (info / "METADATA").write_bytes(
        (
            "Metadata-Version: 2.1\n"
            "Name: Private_Pkg\n"
            "Version: 2.1.0+cu121\n"
            f"Home-page: {url_canary}\n"
            f"Author: {user_canary}\n"
            f"License: Proprietary {url_canary}\n"
        ).encode()
    )
    (info / "direct_url.json").write_text(json.dumps({"url": url_canary}), encoding="utf-8")
    monkeypatch.setattr(inventory_mod, "distributions", lambda: distributions(path=[str(site)]))
    monkeypatch.setenv("USER", user_canary)
    monkeypatch.setenv("USERNAME", user_canary)
    monkeypatch.setenv("PIP_INDEX_URL", url_canary)
    monkeypatch.setenv("SHARPIT_EXTRA_ENV_CANARY", env_canary)

    uploaded: list[bytes] = []
    server = _upload_server(serve, components=[{"purl": "pkg:pypi/private-pkg@2.1.0%2Bcu121"}], uploaded=uploaded)
    environ = {
        "SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track",
        PREFIX + "BASE_URI": server.base_uri,
        PREFIX + "API_KEY": api_key,
        PREFIX + "PROJECT_UUID": UUID,
        PREFIX + "UPLOAD_BOM": "true",
    }
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    settings = load_settings({"state_dir": str(tmp_state_dir)}, environ)
    svc = tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))

    report = svc.scan()

    assert report["scan"]["status"] == "SCANNED"
    assert len(uploaded) == 1
    decoded = base64.b64decode(json.loads(uploaded[0])["bom"]).decode("utf-8")
    bom = json.loads(decoded)
    assert set(bom) == {"bomFormat", "specVersion", "version", "components"}
    assert len(bom["components"]) == 1
    comp = bom["components"][0]
    assert set(comp) == {"type", "bom-ref", "name", "version", "purl"}
    assert comp["name"] == "private-pkg"
    assert comp["version"] == "2.1.0+cu121"
    assert comp["purl"] == "pkg:pypi/private-pkg@2.1.0%2Bcu121"
    for secret in (user_canary, url_canary, env_canary, str(site), api_key, "private.corp.example", "Proprietary"):
        assert secret not in decoded


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("pkg", "1.0 @ https://user:pw@private.corp/pkg.whl"),
        ("pkg", "https://private.corp/pkg-1.0.whl"),
        ("pkg", "/home/alice/pkg"),
        ("pkg", r"C:\Users\alice\pkg"),
        ("/home/alice/pkg", "1.0.0"),
        ("pkg@https://private.corp/a", "1.0.0"),
    ],
)
def test_bom_refuses_url_or_path_in_package_coordinates(name: str, version: str, serve: Serve, api_key: str) -> None:
    rejected = False
    try:
        cyclonedx_bom([Package(name, version, None)])
    except ValueError:
        rejected = True
    assert rejected is True

    uploaded: list[bytes] = []
    server = _upload_server(serve, uploaded=uploaded)
    settings = load_settings(
        {},
        {
            PREFIX + "BASE_URI": server.base_uri,
            PREFIX + "API_KEY": api_key,
            PREFIX + "PROJECT_UUID": UUID,
            PREFIX + "UPLOAD_BOM": "true",
        },
    )
    outcome = create_dependency_track(settings).scan(
        ScanRequest(dependencies=[Package(name, version, None)], candidates=[Package(name, version, None)])
    )
    assert uploaded == []
    assert outcome.status == "PARTIAL"
    assert "refused" in outcome.message


@pytest.mark.parametrize(
    ("name", "version", "purl"),
    [
        ("torch", "2.1+cu121", "pkg:pypi/torch@2.1%2Bcu121"),
        ("Zope.Interface", "1!2.0.post1", "pkg:pypi/zope-interface@1%212.0.post1"),
        ("a", "2004d-beta_1", "pkg:pypi/a@2004d-beta_1"),
    ],
)
def test_bom_accepts_every_spelling_of_a_python_package(name: str, version: str, purl: str) -> None:
    (component,) = cyclonedx_bom([Package(name, version, None)])["components"]
    assert component["version"] == version
    assert component["purl"] == purl


def test_bom_lists_a_package_once() -> None:
    twice = [Package("Foo_Bar", "1.0", "/a"), Package("foo-bar", "1.0", "/b")]
    assert [component["name"] for component in cyclonedx_bom(twice)["components"]] == ["foo-bar"]
