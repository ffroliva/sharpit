"""OWASP Dependency-Track BOM upload and project auto-create (BootUI ``DependencyTrackVulnerabilityProviderTests``).

Every end-to-end case starts from ``SHARPIT_*`` values and ends at the rendered report against a loopback server.
"""

from __future__ import annotations

import base64
import errno
import json
import logging
import os
import secrets
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from importlib.metadata import distributions
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlsplit

import pytest
from fastapi.testclient import TestClient

import sharpit.engine.tools as tools
from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.cli import fail_on
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.vulns.component_bom import cyclonedx_bom
from sharpit.engine.collectors.vulns.dependency_track import create_dependency_track
from sharpit.engine.collectors.vulns.inventory import InventoryRead, Package, read_inventory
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
    packages: tuple[Package, ...] | InventoryRead = (LIB,),
    **environ: str,
) -> VulnerabilityService:
    monkeypatch.setattr(tools, "inventory", lambda: packages)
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
    installed: InventoryRead | None = None,
    limits: dict[str, str] | None = None,
    **settings: str,
) -> dict[str, Any]:
    values = {"BASE_URI": server.base_uri, "API_KEY": api_key, "PROJECT_UUID": UUID, **settings}
    environ = {PREFIX + name: value for name, value in values.items()}
    limited = {"SHARPIT_VULNERABILITIES_" + name: value for name, value in (limits or {}).items()}
    return _service(state_dir, monkeypatch, installed or packages or (LIB,), **environ, **limited).scan()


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
        reply(b"{}", 404)(req)

    server = serve(handler)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")

    assert report["scan"]["status"] == "PARTIAL"  # SCANNED in BootUI, which takes the analysis for finished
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


def _installed(site: Path) -> InventoryRead:
    return read_inventory(lambda: distributions(path=[str(site)]))


def _upload_server(
    serve: Serve,
    *,
    components: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
    uploaded: list[bytes] | None = None,
    accept: Answer | None = None,
    poll: Answer | None = None,
) -> Server:
    comps = components if components is not None else [{"purl": "pkg:pypi/lib@1.0.0"}]
    fnds = findings if findings is not None else []

    def handler(req: BaseHTTPRequestHandler) -> None:
        path = urlsplit(req.path).path
        if req.command == "PUT" and path == "/api/v1/bom":
            if uploaded is not None:
                uploaded.append(getattr(req, "sent", b""))
            (accept or _json_reply({"token": UPLOAD_TOKEN}))(req)
            return
        if path.startswith("/api/v1/event/token/"):
            (poll or _json_reply({"processing": False}))(req)
            return
        if path == "/api/v1/project/lookup":
            _json_reply({"uuid": UUID})(req)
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

    uploaded: list[bytes] = []
    finding = {
        "component": {"purl": "pkg:pypi/lib@1.0.0"},
        "vulnerability": {"vulnId": "CVE-2026-0100", "severity": "HIGH"},
        "analysis": {"isSuppressed": False},
    }
    server = _upload_server(serve, components=[{"purl": "pkg:pypi/lib@1.0.0"}], findings=[finding], uploaded=uploaded)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, installed=_installed(site), UPLOAD_BOM="true")

    assert uploaded == []
    assert ("PUT", "/api/v1/bom") not in _request_paths(server)
    assert ("GET", f"/api/v1/component/project/{UUID}") in _request_paths(server)
    assert ("GET", f"/api/v1/finding/project/{UUID}") in _request_paths(server)
    assert report["scan"]["status"] == "PARTIAL"
    host = urlsplit(server.base_uri).netloc
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but the upload to {host} (project {UUID}) was refused, because the dependency "
        "inventory is incomplete and an upload replaces the project's component list. "
        "1 installed distribution could not be read and is missing from this inventory."
    )
    assert [v["id"] for v in report["dependencies"][0]["vulnerabilities"]] == ["CVE-2026-0100"]


# new: importlib.metadata hides the error of the folder, so the list looks complete and would replace the project
def test_a_folder_that_cannot_be_listed_refuses_the_upload(
    serve: Serve, tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    for name in ("lib", "hidden"):
        (tmp_path / name).mkdir()
        _dist_info(tmp_path / name, f"{name}-1.0.0.dist-info", f"Name: {name}\nVersion: 1.0.0\n".encode())
    listdir = os.listdir

    def fail(path: Any = ".") -> list[str]:
        if Path(path) == tmp_path / "hidden":
            raise PermissionError(errno.EACCES, "denied")
        return listdir(path)

    with monkeypatch.context() as patched:
        patched.setattr(sys, "path", [str(tmp_path / "lib"), str(tmp_path / "hidden")])
        patched.setattr(os, "listdir", fail)
        installed = read_inventory()
    server = _upload_server(serve)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, installed=installed, UPLOAD_BOM="true")["scan"]
    assert _upload_requests(server) == []
    assert scan["status"] == "PARTIAL"
    assert "was refused, because the dependency inventory is incomplete" in scan["message"]


def test_empty_inventory_with_unreadable_distribution_never_uploads(
    serve: Serve, tmp_path: Path, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    _dist_info(site, "broken-0.0.dist-info", b"Metadata-Version: 2.1\nName: broken\n")

    server = _upload_server(serve)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, installed=_installed(site), UPLOAD_BOM="true")

    assert server.requests == []
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"No PyPI distributions were discovered to scan. {_announced(server)} {NOTHING_UPLOADED} "
        "1 installed distribution could not be read and is missing from this inventory."
    )


def _announced(server: Server, project: str = f"project {UUID}") -> str:
    host = urlsplit(server.base_uri).netloc
    return (
        f"A scan uploads the names and versions of all installed packages to {host} ({project}), "
        "which replaces the project's component list."
    )


NOTHING_UPLOADED = "Nothing was uploaded, because the list is empty."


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
    scan = svc.scan()["scan"]
    assert scan["status"] == "SCANNED"
    assert scan["message"] == f"No PyPI distributions were discovered to scan. {_announced(server)} {NOTHING_UPLOADED}"
    assert server.requests == []

    # Direct provider call with an empty inventory also refuses upload
    settings = load_settings({}, environ)
    outcome = create_dependency_track(settings).scan(ScanRequest(dependencies=[], candidates=[]))
    assert ("PUT", "/api/v1/bom") not in _request_paths(server)
    assert outcome.status == "PARTIAL"
    assert "empty" in outcome.message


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
    monkeypatch.setenv("USER", user_canary)
    monkeypatch.setenv("USERNAME", user_canary)
    monkeypatch.setenv("PIP_INDEX_URL", url_canary)
    monkeypatch.setenv("SHARPIT_EXTRA_ENV_CANARY", env_canary)

    uploaded: list[bytes] = []
    server = _upload_server(serve, components=[{"purl": "pkg:pypi/private-pkg@2.1.0%2Bcu121"}], uploaded=uploaded)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, installed=_installed(site), UPLOAD_BOM="true")

    assert report["scan"]["status"] == "PARTIAL"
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


def _upload_requests(server: Server) -> list[dict[str, Any]]:
    return [json.loads(body) for method, _path, _headers, body in server.requests if method == "PUT"]


def _sent(server: Server, project: str = f"project {UUID}", verb: str = "were uploaded to") -> str:
    host = urlsplit(server.base_uri).netloc
    return (
        f" The names and versions of all installed packages {verb} {host} ({project}); "
        "an upload replaces the project's component list."
    )


FINISHED = (
    " The server accepted the list and reports it as processed; sharpit cannot confirm that its analysis has ended, "
    "so findings may be missing."
)


def _not_accepted(server: Server, project: str = f"project {UUID}") -> str:
    host = urlsplit(server.base_uri).netloc
    return (
        f" The names and versions of all installed packages were sent to {host} ({project}), "
        "which did not accept them. An upload replaces the project's component list."
    )


def _by_name(name: str = "orders", version: str = "1.0") -> dict[str, str]:
    return {"PROJECT_UUID": "", "PROJECT_NAME": name, "PROJECT_VERSION": version}


# new: the report says where the package list went, whatever the outcome
def test_a_scan_with_an_upload_names_the_server_and_the_project(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "PARTIAL"
    assert scan["message"] == f"Scan completed against {NAME}.{_sent(server)}{FINISHED}"


PAGE_TEXTS = Path(__file__).parents[2] / "fixtures" / "dependency_track_upload_texts.json"


# new: the tests of the Dependencies page read these texts, so a changed wording must reach them
def test_the_page_is_tested_with_the_texts_of_the_server(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    refusing = _upload_server(serve, accept=_json_reply({}, 500))
    settings = _by_name() | {"UPLOAD_BOM": "true"}
    environ = {"BASE_URI": server.base_uri, "API_KEY": api_key, **settings}
    before = _service(tmp_state_dir, monkeypatch, **{PREFIX + name: value for name, value in environ.items()}).report()
    texts = {
        "scanner": before["scan"]["scanner"],
        "announcement": _announced(server, "project 'orders' version '1.0'"),
        "before": before["scan"]["message"],
        "scanned": _scan(tmp_state_dir, monkeypatch, api_key, server, **settings)["scan"]["message"],
        "failed": _scan(tmp_state_dir, monkeypatch, api_key, refusing, **settings)["scan"]["message"],
    }
    assert before["scan"]["message"].endswith(texts["announcement"])
    hosts = [urlsplit(each.base_uri).netloc for each in (server, refusing)]
    shown = {name: text.replace(hosts[0], "dt.test").replace(hosts[1], "dt.test") for name, text in texts.items()}
    assert shown == json.loads(PAGE_TEXTS.read_text(encoding="utf-8"))


UNCONFIRMED = (
    "The package list was uploaded to Dependency-Track, and sharpit cannot confirm that the analysis on the server has "
    "ended: findings may be missing."
)


# new: a client that reads only the evidence learns it too, whatever the server said about the analysis
@pytest.mark.parametrize("poll", [{"processing": False}, {"processing": False, "status": "COMPLETED"}, {}])
def test_an_upload_leaves_a_limitation_in_the_evidence(
    poll: dict[str, Any], serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=_json_reply(poll))
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")
    assert UNCONFIRMED in report["evidence"]["limitations"]
    assert report["evidence"]["coverageComplete"] is False
    assert report["scan"]["status"] == "PARTIAL"


def test_an_analysis_cut_off_by_the_deadline_leaves_the_limitation(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=_json_reply({"processing": True}))
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, limits={"SCAN_TIMEOUT": "600ms"}, UPLOAD_BOM="true")
    assert UNCONFIRMED in report["evidence"]["limitations"]


# the genuine case: a scan that sent no list has nothing to confirm
@pytest.mark.parametrize(
    ("packages", "upload", "status", "limitations"),
    [
        ((LIB,), "false", "SCANNED", []),
        (
            (LIB, Package("pkg", "not a version", None)),
            "true",
            "PARTIAL",
            ["Some advisory details were unavailable or could not be fully interpreted."],
        ),
    ],
)
def test_a_scan_without_an_upload_has_no_such_limitation(
    packages: tuple[Package, ...],
    upload: str,
    status: str,
    limitations: list[str],
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    server = _upload_server(serve)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, *packages, UPLOAD_BOM=upload)
    assert _upload_requests(server) == []
    assert report["scan"]["status"] == status
    assert report["evidence"] == {"usable": True, "coverageComplete": not limitations, "limitations": limitations}


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_every_surface_carries_the_limitation_of_an_upload(
    exposure: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    with _console(tmp_state_dir, monkeypatch, api_key, server, mcp_enabled="ON", expose_values=exposure) as client:
        reports = {
            "scan": client.post(f"{API}/vulnerabilities/scan").json(),
            "cli scan": client.post(f"{API}/cli/tools/vulnerabilities_scan", json={}).json(),
            "page": client.get(f"{API}/vulnerabilities").json(),
            "cli": client.post(f"{API}/cli/tools/get_vulnerabilities_report", json={}).json(),
            "mcp": json.loads(_mcp(client, "get_vulnerabilities_report").json()["result"]["content"][0]["text"]),
        }
    assert {where: report["evidence"]["limitations"] for where, report in reports.items()} == {
        where: [UNCONFIRMED] for where in reports
    }


# new: a gate passes on the findings it was given, and says that this is no proof
def test_a_gate_on_a_scan_with_an_upload_points_to_the_evidence(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")
    verdict = fail_on.evaluate(report, fail_on.parse("vulnerabilities_scan", "high"), "vulnerabilities_scan")
    assert verdict.exit_code == 0
    assert "note: the scan is PARTIAL" in verdict.message
    assert "see the evidence in the output" in verdict.message


# new: BootUI reads a missing token as a finished analysis
@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ({}, "did not return an upload token."),
        ({"token": " "}, "did not return an upload token."),
        ({"token": 7}, "did not return an upload token."),
        ({"token": "a\nb"}, "returned an invalid upload token."),
    ],
)
def test_an_upload_without_a_usable_token_is_an_error(
    answer: dict[str, Any], cause: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply(answer))
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert scan["message"] == f"{NAME} scan failed: {NAME} BOM upload {cause}{_sent(server)}"
    assert _request_paths(server) == [("PUT", "/api/v1/bom")]


@pytest.mark.parametrize("token", ["a/b?c#d e%2F", "a..b;c=1", "\u00fc\\n"])
def test_the_upload_token_is_one_encoded_path_segment(
    token: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply({"token": token}))
    _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")
    assert server.requests[1][1] == f"/api/v1/event/token/{quote(token, safe='')}"


def test_an_upload_token_that_leaves_its_path_is_never_requested(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply({"token": "../../project"}))
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert _request_paths(server) == [("PUT", "/api/v1/bom")]


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"processing": None},
        {"processing": "false"},
        {"processing": False, "status": "PAUSED"},
        {"processing": False, "status": "IN_PROGRESS"},
        {"processing": True, "status": "COMPLETED"},
    ],
)
def test_an_unknown_analysis_state_is_partial_and_reading_goes_on(
    state: dict[str, Any], serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=_json_reply(state))
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")
    cause = "but BOM analysis returned an unknown state."
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"Scan completed against {NAME}, {cause}{_sent(server)}"
    assert report["dependencies"][0]["assessment"]["detailAssessmentComplete"] is False
    assert ("GET", f"/api/v1/finding/project/{UUID}") in _request_paths(server)


@pytest.mark.parametrize("status", ["COMPLETED", "completed"])
def test_a_finished_analysis_with_a_status_is_read_in_full(
    status: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=_json_reply({"processing": False, "status": status}))
    report = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")
    assert report["scan"]["message"].endswith(FINISHED)
    assert report["dependencies"][0]["assessment"]["detailAssessmentComplete"] is True


@pytest.mark.parametrize(
    ("poll", "cause"),
    [
        (_json_reply({"processing": False, "status": "failed"}), "BOM analysis workflow reported status FAILED."),
        (_json_reply({}, 500), "BOM processing poll returned HTTP 500."),
        (
            _json_reply({}, 403),
            "BOM processing poll returned HTTP 403 (API key lacks required permissions such as "
            "VIEW_PORTFOLIO / VIEW_VULNERABILITY / BOM_UPLOAD).",
        ),
    ],
)
def test_a_failed_analysis_is_an_error_that_names_the_target(
    poll: Answer, cause: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=poll)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert scan["message"] == f"{NAME} scan failed: {NAME} {cause}{_sent(server)}"


def test_the_scan_deadline_ends_the_wait_for_the_analysis(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, poll=_json_reply({"processing": True}))
    limits = {"SCAN_TIMEOUT": "600ms"}
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, limits=limits, UPLOAD_BOM="true")["scan"]
    cause = "but the scan deadline was reached while waiting for BOM analysis."
    assert scan["status"] == "PARTIAL"
    assert scan["packagesScanned"] == 0
    assert scan["message"] == f"Scan completed against {NAME}, {cause}{_sent(server)}"
    assert len(_upload_requests(server)) == 1


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        (401, f"authentication failed; check {PREFIX}API_KEY"),
        (403, "API key lacks required permissions such as BOM_UPLOAD"),
        (404, "the project was not found in Dependency-Track; check the project settings and the base URI"),
        (429, "rate limit exceeded"),
    ],
)
def test_a_refused_upload_is_an_error_and_sends_nothing_more(
    status: int, cause: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply({}, status))
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert (
        scan["message"]
        == f"{NAME} scan failed: {NAME} BOM upload returned HTTP {status} ({cause}).{_not_accepted(server)}"
    )
    assert _request_paths(server) == [("PUT", "/api/v1/bom")]


# new: a redirect is not followed, but it answers a request that carried the list
def test_a_redirected_upload_says_that_the_list_was_sent(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=reply(b"", 307, Location="https://elsewhere.test/api/v1/bom"))
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert scan["message"].endswith(f"to the final address.{_not_accepted(server)}")
    assert _request_paths(server) == [("PUT", "/api/v1/bom")]


# a connection that was never made carried nothing, and the next scan uploads: the text says both
def test_an_unreachable_server_is_not_said_to_have_the_list(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):  # the message names a proxy variable
        monkeypatch.delenv(name, raising=False)
    unreachable: Any = SimpleNamespace(base_uri="http://127.0.0.1:1")
    message = _scan(tmp_state_dir, monkeypatch, api_key, unreachable, UPLOAD_BOM="true")["scan"]["message"]
    failed = f"{NAME} scan failed: {NAME} BOM upload failed: the server could not be reached."
    assert message == f"{failed} Nothing was uploaded. {_announced(unreachable)}"


# new: Dependency-Track 4.13.6 answers 401, not 403, when the key may upload but not create the project
@pytest.mark.parametrize(
    ("status", "cause"),
    [
        (401, f"authentication failed, or the API key lacks PROJECT_CREATION_UPLOAD; check {PREFIX}API_KEY"),
        (403, "API key lacks required permissions such as BOM_UPLOAD / PROJECT_CREATION_UPLOAD"),
    ],
)
def test_a_refused_creation_names_the_permission(
    status: int, cause: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply({}, status))
    settings = _by_name() | {"UPLOAD_BOM": "true", "AUTO_CREATE": "true"}
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, **settings)["scan"]
    target = "project 'orders' version '1.0'"
    refusal = f"{NAME} scan failed: {NAME} BOM upload returned HTTP {status} ({cause})."
    assert scan["message"] == refusal + _not_accepted(server, target)


def _hang_up(handler: BaseHTTPRequestHandler) -> None:
    handler.close_connection = True


@pytest.mark.parametrize(
    ("accept", "cause"),
    [
        (_hang_up, "failed: the connection broke."),
        (_json_reply({}, 500), "returned HTTP 500."),
        (reply(b"<html>"), "did not return the expected JSON."),
    ],
)
def test_an_upload_with_an_unknown_outcome_is_not_retried_and_names_the_target(
    accept: Answer, cause: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=accept)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    note = _sent(server, verb="may have reached")
    assert scan["status"] == "ERROR"
    assert scan["message"] == f"{NAME} scan failed: {NAME} BOM upload {cause}{note}"
    assert _request_paths(server) == [("PUT", "/api/v1/bom")]


# new: a connection that ends while the list is on its way may have delivered a part of it
@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (ConnectionResetError(errno.ECONNRESET, "reset"), "the connection broke."),
        (TimeoutError("timed out"), "no complete answer in time."),
    ],
)
def test_a_connection_that_breaks_during_the_upload_names_the_target(
    error: OSError,
    cause: str,
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    sendall = socket.socket.sendall

    def break_in_the_body(self: socket.socket, data: Any, *flags: int) -> None:
        if bytes(data[:1]) == b"{" and b'"bom"' in data:
            self.send(data[:20])
            raise error
        sendall(self, data, *flags)

    monkeypatch.setattr(socket.socket, "sendall", break_in_the_body)
    server = _upload_server(serve)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    note = _sent(server, verb="may have reached")
    assert scan["message"] == f"{NAME} scan failed: {NAME} BOM upload failed: {cause}{note}"


def test_a_failed_read_after_the_upload_names_the_target(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    def answer(req: BaseHTTPRequestHandler) -> None:
        body: dict[str, Any] = {"token": UPLOAD_TOKEN, "processing": False}
        _json_reply(body, 500 if "/component/" in req.path else 200)(req)

    server = serve(answer)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true")["scan"]
    assert scan["status"] == "ERROR"
    assert scan["message"].endswith(f"project components lookup returned HTTP 500.{_sent(server)}{FINISHED}")


# new: a lone surrogate passes the JSON body of the upload and breaks the address of the project lookup after it
def test_an_unexpected_error_after_the_upload_names_the_target(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    settings = _by_name("orders\ud800") | {"UPLOAD_BOM": "true"}
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, **settings)["scan"]
    assert len(_upload_requests(server)) == 1
    assert scan["status"] == "ERROR"
    note = f"{_announced(server, "project 'orders' version '1.0'")} This scan may already have done so."
    assert scan["message"] == f"{NAME} scan failed because of an unexpected provider error. {note}"


# new: the reason why nothing was uploaded outlives a later step that fails
@pytest.mark.parametrize(
    ("name", "failing", "answer", "failure"),
    [
        (
            "orders",
            "/project/lookup",
            _json_reply({}, 404),
            f": {NAME} project lookup returned HTTP 404 (the project was not found in Dependency-Track; "
            "check the project settings and the base URI).",
        ),
        ("orders", "/project/lookup", _json_reply({}), f": {NAME} project lookup did not return a valid project UUID."),
        ("orders", "/component/", _json_reply({}, 500), f": {NAME} project components lookup returned HTTP 500."),
        ("orders", "/finding/", _json_reply({}, 500), f": {NAME} project findings lookup returned HTTP 500."),
        ("orders\ud800", "no request", _json_reply({}), " because of an unexpected provider error."),
    ],
)
def test_a_refused_upload_keeps_its_reason_when_a_later_step_fails(
    name: str,
    failing: str,
    answer: Answer,
    failure: str,
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    def handler(req: BaseHTTPRequestHandler) -> None:
        (answer if failing in req.path else _json_reply({"uuid": UUID} if "/lookup" in req.path else []))(req)

    server = serve(handler)
    settings = _by_name(name) | {"UPLOAD_BOM": "true", "AUTO_CREATE": "true"}
    invalid = Package("pkg", "not a version", None)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, LIB, invalid, **settings)["scan"]
    host = urlsplit(server.base_uri).netloc
    assert _upload_requests(server) == []
    assert scan["status"] == "ERROR"
    assert scan["message"] == (
        f"{NAME} scan failed{failure} The upload to {host} (project 'orders' version '1.0') was refused, because the "
        "dependency inventory contains an unreadable package and an upload replaces the project's component list."
    )


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (_by_name(), {"projectName": "orders", "projectVersion": "1.0"}),
        (_by_name() | {"AUTO_CREATE": "true"}, {"projectName": "orders", "projectVersion": "1.0", "autoCreate": True}),
        ({"AUTO_CREATE": "true"}, {"project": UUID}),
    ],
)
def test_the_upload_names_the_project_and_creates_it_only_when_asked_by_name(
    settings: dict[str, str],
    expected: dict[str, Any],
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    server = _upload_server(serve)
    scan = _scan(tmp_state_dir, monkeypatch, api_key, server, UPLOAD_BOM="true", **settings)["scan"]
    (payload,) = _upload_requests(server)
    del payload["bom"]
    assert payload == expected
    assert scan["status"] == "PARTIAL"


@pytest.mark.parametrize("auto_create", ["true", "false"])
def test_an_absent_project_says_how_it_is_created(
    auto_create: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve, accept=_json_reply({}, 404))
    settings = _by_name() | {"UPLOAD_BOM": "true", "AUTO_CREATE": auto_create}
    message = _scan(tmp_state_dir, monkeypatch, api_key, server, **settings)["scan"]["message"]
    assert (f"create it first or set {PREFIX}AUTO_CREATE=true" in message) is (auto_create == "false")


# new: the console names the server and the project before anyone starts the scan
@pytest.mark.parametrize("auto_create", ["true", "false"])
def test_the_report_before_a_scan_announces_the_upload_and_sends_nothing(
    auto_create: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    values = {"BASE_URI": server.base_uri, "API_KEY": api_key, "UPLOAD_BOM": "true", "AUTO_CREATE": auto_create}
    environ = {PREFIX + name: value for name, value in (values | _by_name()).items()}
    message = _service(tmp_state_dir, monkeypatch, **environ).report()["scan"]["message"]
    host = urlsplit(server.base_uri).netloc
    created = " A project that does not exist is created." if auto_create == "true" else ""
    assert message.endswith(
        " A scan uploads the names and versions of all installed packages to "
        f"{host} (project 'orders' version '1.0'), which replaces the project's component list.{created}"
    )
    assert server.requests == []


# new: Dependency-Track creates a project by name and version only, so a UUID never announces a new project
def test_a_project_uuid_is_never_announced_as_created(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
):
    values = {"BASE_URI": "http://127.0.0.1:9", "API_KEY": api_key, "UPLOAD_BOM": "true", "AUTO_CREATE": "true"}
    environ = {PREFIX + name: value for name, value in (values | {"PROJECT_UUID": UUID}).items()}
    message = _service(tmp_state_dir, monkeypatch, **environ).report()["scan"]["message"]
    assert f"(project {UUID})" in message
    assert "is created" not in message


def test_a_credential_typed_into_a_project_setting_is_masked(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    planted = "ghp_" + secrets.token_hex(18)
    server = _upload_server(serve)
    settings = _by_name(planted, "1.0\x1b[31m") | {"UPLOAD_BOM": "true"}
    message = _scan(tmp_state_dir, monkeypatch, api_key, server, **settings)["scan"]["message"]
    assert "version '1.0[31m'" in message
    assert planted not in message


# new: a credential of sharpit itself has no shape that a mask knows
@pytest.mark.parametrize("setting", ["PROJECT_NAME", "PROJECT_VERSION"])
@pytest.mark.parametrize("planted", ["API key", "access token", "identity key"])
@pytest.mark.parametrize("written", [str, lambda secret: quote(secret, safe="")], ids=["plain", "percent-encoded"])
def test_a_credential_of_sharpit_in_a_project_setting_is_masked(
    written: Callable[[str], str], planted: str, setting: str, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("API key", "access token", "identity key")
    secrets_by_name = {name: "plain/words/" * 3 + secrets.token_urlsafe(4) for name in names}
    values = {"BASE_URI": "http://127.0.0.1:9", "API_KEY": secrets_by_name["API key"], "UPLOAD_BOM": "true"}
    values |= _by_name() | {setting: f"x {written(secrets_by_name[planted])} y"}
    environ = {PREFIX + name: value for name, value in values.items()}
    environ["SHARPIT_AUTHENTICATION_TOKEN"] = secrets_by_name["access token"]
    environ["SHARPIT_IDENTITY_KEY"] = secrets_by_name["identity key"]
    message = _service(tmp_state_dir, monkeypatch, **environ).report()["scan"]["message"]
    assert "'x ****** y'" in message
    assert written(secrets_by_name[planted]) not in message


@contextmanager
def _console(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str, server: Server, **options: Any
) -> Iterator[TestClient]:
    """The installed console of an application whose settings upload to ``server``."""
    monkeypatch.setattr(tools, "inventory", lambda: [LIB])
    token = secrets.token_hex(20)
    values = {"base_uri": server.base_uri, "api_key": api_key, "project_uuid": UUID, "upload_bom": True}
    settings: dict[str, Any] = {f"vulnerabilities_dependency_track_{name}": value for name, value in values.items()}
    settings |= {"vulnerabilities_provider": "dependency-track", "authentication_token": token}
    app = FastAPI()
    install(app, enabled="ON", state_dir=str(state_dir), **(settings | options))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


API = "/sharpit/api"


def _rest_scan(client: TestClient) -> int:
    return client.post(f"{API}/vulnerabilities/scan").status_code


def _cli_scan(client: TestClient) -> int:
    return client.post(f"{API}/cli/tools/vulnerabilities_scan", json={}).status_code


def _mcp(client: TestClient, tool: str) -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post(f"{API}/mcp", json=call)


@pytest.mark.parametrize("scan", [_rest_scan, _cli_scan])
@pytest.mark.parametrize(
    ("options", "statuses", "uploads"),
    [
        ({}, (200, 200), 1),  # the control: the same request uploads when nothing refuses it
        ({"read_only": True}, (403, 403), 0),
        ({"panels": {"vulnerabilities": {"read_only": True}}}, (403, 403), 0),
        ({"panels": {"vulnerabilities": {"enabled": False}}}, (403, 403), 0),
        ({"cli_enabled": False}, (200, 503), None),
    ],
)
def test_a_refused_scan_sends_nothing(
    options: dict[str, Any],
    statuses: tuple[int, int],
    uploads: int | None,
    scan: Callable[[TestClient], int],
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    server = _upload_server(serve)
    expected = (1 if scan is _rest_scan else 0) if uploads is None else uploads
    with _console(tmp_state_dir, monkeypatch, api_key, server, **options) as client:
        assert scan(client) == statuses[scan is _cli_scan]
    assert len(_upload_requests(server)) == expected
    assert bool(server.requests) is bool(expected)


@pytest.mark.parametrize("mcp", ["ON", "OFF"])
def test_the_scan_is_not_an_mcp_tool_so_mcp_never_uploads(
    mcp: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    with _console(tmp_state_dir, monkeypatch, api_key, server, mcp_enabled=mcp) as client:
        answer = _mcp(client, "vulnerabilities_scan").text
    assert "replaces the project" not in answer
    assert server.requests == []


# new: the caller stops waiting before the scan ends, so the refusal says what goes on
@pytest.mark.parametrize("upload", [True, False])
def test_a_scan_past_the_time_limit_says_that_the_upload_goes_on(
    upload: bool, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    answered = threading.Event()

    def answer_later(handler: BaseHTTPRequestHandler) -> None:
        answered.wait(10)
        _json_reply({"token": UPLOAD_TOKEN, "uuid": UUID})(handler)

    server = serve(answer_later)
    options: dict[str, Any] = {"cli_execution_timeout": 0.1, "vulnerabilities_dependency_track_upload_bom": upload}
    with _console(tmp_state_dir, monkeypatch, api_key, server, **options) as client:
        answer = client.post(f"{API}/cli/tools/vulnerabilities_scan", json={})
        answered.set()
    assert answer.status_code == 504
    goes_on = f". The scan goes on in the application. {_announced(server)}" if upload else ""
    assert answer.json()["error"] == f"MCP tool execution timed out{goes_on}"


def test_no_read_uploads(
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
    no_side_effects: SideEffectGuard,
) -> None:
    server = _upload_server(serve)
    host = urlsplit(server.base_uri).netloc
    no_side_effects.unblock_network()  # the event loop of TestClient opens a socket pair on Windows
    with _console(tmp_state_dir, monkeypatch, api_key, server, mcp_enabled="ON") as client:
        no_side_effects.block_network()
        texts = [client.get(f"{API}/{path}").text for path in ("vulnerabilities", "overview", "config", "cli")]
        texts.append(_mcp(client, "get_vulnerabilities_report").text)
        texts.append(client.post(f"{API}/cli/tools/get_vulnerabilities_report", json={}).text)
        no_side_effects.unblock_network()
    announced = [f"uploads the names and versions of all installed packages to {host}" in text for text in texts]
    assert announced == [True, False, False, True, True, True]
    assert no_side_effects.violations == []
    assert server.requests == []


# new: the exposure setting hides free text, not the server and the project that a scan changes
@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_every_surface_that_starts_or_announces_a_scan_names_the_target(
    exposure: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    planted = "ghp_" + secrets.token_hex(18)
    project = {"project_uuid": None, "project_name": f"orders {planted} {api_key}", "project_version": "1.0"}
    options = {f"vulnerabilities_dependency_track_{name}": value for name, value in project.items()}
    console = _console(tmp_state_dir, monkeypatch, api_key, server, mcp_enabled="ON", expose_values=exposure, **options)
    with console as client:

        def announced() -> dict[str, str]:
            return {
                "page": client.get(f"{API}/vulnerabilities").text,
                "mcp": _mcp(client, "get_vulnerabilities_report").text,
                "cli": client.post(f"{API}/cli/tools/get_vulnerabilities_report", json={}).text,
                "tool list": client.get(f"{API}/cli").text,
            }

        texts = {f"{where} before": text for where, text in announced().items()}
        texts["scan"] = client.post(f"{API}/vulnerabilities/scan").text
        texts["cli scan"] = client.post(f"{API}/cli/tools/vulnerabilities_scan", json={}).text
        texts |= {f"{where} after": text for where, text in announced().items()}
    target = f"{urlsplit(server.base_uri).netloc} (project 'orders ****** ******' version '1.0')"
    assert [where for where, text in texts.items() if target not in text] == []
    assert [where for where, text in texts.items() if planted in text] == []
    assert [where for where, text in texts.items() if api_key in text] == []


# the genuine case: without an upload there is no target to name, and the free text stays hidden
def test_metadata_only_hides_the_message_of_a_scan_that_uploads_nothing(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    server = _upload_server(serve)
    options: dict[str, Any] = {"vulnerabilities_dependency_track_upload_bom": False, "expose_values": "METADATA_ONLY"}
    with _console(tmp_state_dir, monkeypatch, api_key, server, **options) as client:
        report = client.post(f"{API}/cli/tools/get_vulnerabilities_report", json={}).json()
        page = client.get(f"{API}/vulnerabilities").json()
    assert report["scan"]["message"] is None
    assert page["scan"]["message"].startswith("Dependency inventory loaded.")  # the page offers no scan without it


# new: an agent reads the tool list before it runs the scan
@pytest.mark.parametrize(
    ("options", "named"),
    [
        ({}, True),
        ({"vulnerabilities_enabled": False}, False),
        ({"vulnerabilities_dependency_track_upload_bom": False}, False),
        ({"read_only": True}, False),
        ({"panels": {"vulnerabilities": {"read_only": True}}}, False),
        ({"panels": {"vulnerabilities": {"enabled": False}}}, False),
    ],
)
def test_the_scan_tool_names_the_server_only_when_it_uploads(
    options: dict[str, Any],
    named: bool,
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    server = _upload_server(serve)
    with _console(tmp_state_dir, monkeypatch, api_key, server, **options) as client:
        described = {tool["name"]: tool["description"] for tool in client.get(f"{API}/cli").json()["tools"]}
    host = urlsplit(server.base_uri).netloc
    assert [name for name, text in described.items() if host in text] == ["vulnerabilities_scan"] * named


WITHOUT_UPLOAD = f"{PREFIX}AUTO_CREATE has no effect without {PREFIX}UPLOAD_BOM=true"
WITH_UUID = f"{PREFIX}AUTO_CREATE has no effect with {PREFIX}PROJECT_UUID: it needs a project name and version"


@pytest.mark.parametrize(
    ("settings", "warnings"),
    [
        ({}, ()),
        ({"UPLOAD_BOM": "true"}, ()),
        (_by_name() | {"UPLOAD_BOM": "true", "AUTO_CREATE": "true"}, ()),
        (_by_name() | {"AUTO_CREATE": "true"}, (WITHOUT_UPLOAD,)),
        ({"PROJECT_UUID": UUID, "AUTO_CREATE": "true"}, (WITHOUT_UPLOAD,)),
        ({"PROJECT_UUID": UUID, "UPLOAD_BOM": "true", "AUTO_CREATE": "true"}, (WITH_UUID,)),
        (_by_name() | {"PROJECT_UUID": UUID, "UPLOAD_BOM": "true", "AUTO_CREATE": "true"}, (WITH_UUID,)),
    ],
)
def test_auto_create_without_effect_is_a_warning(settings: dict[str, str], warnings: tuple[str, ...]) -> None:
    assert load_settings({}, {PREFIX + name: value for name, value in settings.items()}).warnings == warnings


def test_auto_create_without_upload_warns_once_at_start_and_writes_nothing(
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    api_key: str,
) -> None:
    server = _upload_server(serve)
    options = {"upload_bom": False, "auto_create": True}
    named = {f"vulnerabilities_dependency_track_{name}": value for name, value in options.items()}
    with (
        caplog.at_level(logging.WARNING, "sharpit"),
        _console(tmp_state_dir, monkeypatch, api_key, server, **named) as client,
    ):
        assert _rest_scan(client) == 200
        client.get(f"{API}/vulnerabilities")
    assert sum(WITHOUT_UPLOAD in message for message in caplog.messages) == 1
    assert _upload_requests(server) == []
    assert server.requests != []
