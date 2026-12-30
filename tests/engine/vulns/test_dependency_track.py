"""OWASP Dependency-Track, read mode (BootUI ``DependencyTrackVulnerabilityProviderTests``).

Every case starts from ``SHARPIT_*`` values and ends at the rendered report, against a loopback server. The answers of
``tests/live/dependency_track/answers`` were recorded from Dependency-Track 4.13.6.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import sharpit.engine.tools as tools
from conftest import SideEffectGuard
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.vulns.dependency_track_wire import read_findings
from sharpit.engine.collectors.vulns.epss import EpssClient, EpssResult
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.context import SharpitContext
from sharpit.settings import load_settings
from vulns.loopback import Answer, Serve, Server, reply

ANSWERS = Path(__file__).parents[2] / "live" / "dependency_track" / "answers"
PREFIX = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
UUID = "38640b33-4ba9-4733-bdab-cbfc40c6f8aa"
NAME = "OWASP Dependency-Track"
FAILED = f"{NAME} scan failed: {NAME}"
LIB = Package("lib", "1.0.0", None)


@pytest.fixture
def token() -> str:
    return secrets.token_hex(24)


class DependencyTrack:
    """Answers by path; ``components`` and ``findings`` hold the pages by page number, the last one repeated."""

    def __init__(self, components: list[Answer], findings: list[Answer], lookup: Answer | None = None) -> None:
        self.pages = {"component": components, "finding": findings}
        self.lookup = lookup

    def __call__(self, handler: BaseHTTPRequestHandler) -> None:
        parts = urlsplit(handler.path)
        if parts.path == "/api/v1/project/lookup" and self.lookup is not None:
            self.lookup(handler)
            return
        kind = parts.path.split("/")[3]
        pages = self.pages[kind]
        page = int(parse_qs(parts.query).get("pageNumber", ["1"])[0])
        pages[min(page, len(pages)) - 1](handler)


def items(body: object, total: object | None = None, status: int = 200) -> Answer:
    headers = {} if total is None else {"X_Total_Count": str(total)}
    return reply(json.dumps(body).encode(), status, **headers)


def recorded(name: str) -> Answer:
    saved = json.loads((ANSWERS / f"4.13.6-{name}.json").read_text(encoding="utf-8"))
    body = saved["body"]
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return reply(raw, saved["status"], **({} if saved["total"] is None else {"X_Total_Count": saved["total"]}))


def component(purl: str | None = "pkg:pypi/lib@1.0.0", **fields: Any) -> dict[str, Any]:
    return {**({} if purl is None else {"purl": purl}), **fields}


def finding(vuln_id: str | None = "CVE-2026-0001", purl: str = "pkg:pypi/lib@1.0.0", **parts: Any) -> dict[str, Any]:
    vulnerability = {"vulnId": vuln_id, "severity": "HIGH", **parts.pop("vulnerability", {})}
    return {
        "component": component(purl),
        "vulnerability": vulnerability,
        "analysis": {"isSuppressed": False},
        **parts,
    }


def service(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, packages: tuple[Package, ...] = (LIB,), **environ: str
) -> VulnerabilityService:
    monkeypatch.setattr(tools, "inventory", lambda: list(packages))
    values = {"SHARPIT_VULNERABILITIES_PROVIDER": "dependency-track", **environ}
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    settings = load_settings({"state_dir": str(state_dir)}, values)
    return tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))


class Scan:
    """Scans ``packages`` against ``server`` for the project ``UUID``, unless ``settings`` say otherwise."""

    def __init__(self, state_dir: Path, monkeypatch: pytest.MonkeyPatch, token: str) -> None:
        self._state_dir, self._monkeypatch, self._token = state_dir, monkeypatch, token

    def __call__(
        self, server: Server, *packages: Package, limits: dict[str, str] | None = None, **settings: str
    ) -> Any:
        values = {"BASE_URI": server.base_uri, "API_KEY": self._token, "PROJECT_UUID": UUID, **settings}
        environ = {PREFIX + name: value for name, value in values.items()}
        limited = {"SHARPIT_VULNERABILITIES_" + name: value for name, value in (limits or {}).items()}
        return service(self._state_dir, self._monkeypatch, packages or (LIB,), **environ, **limited).scan()


@pytest.fixture
def scan(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, token: str) -> Scan:
    return Scan(tmp_state_dir, monkeypatch, token)


def row(report: Any, name: str = "lib") -> Any:
    return next(dep for dep in report["dependencies"] if dep["artifactId"] == name)


def ids(report: Any, name: str = "lib") -> list[str]:
    return [found["id"] for found in row(report, name)["vulnerabilities"]]


def only(report: Any) -> Any:
    """The one finding of ``lib``, or a dict without its keys."""
    found = row(report)["vulnerabilities"]
    return found[0] if len(found) == 1 else {}


def paths(server: Server) -> list[str]:
    return [urlsplit(path).path for _method, path, _headers, _body in server.requests]


# --- settings --------------------------------------------------------------------------------------------------------


def disabled(state_dir: Path, monkeypatch: pytest.MonkeyPatch, **settings: str) -> tuple[bool, str, str]:
    svc = service(state_dir, monkeypatch, **{PREFIX + name: value for name, value in settings.items()})
    unscanned, refused = svc.report(), svc.scan()
    assert unscanned["scan"]["message"] == refused["scan"]["message"]
    return unscanned["scanningEnabled"], refused["scan"]["status"], refused["scan"]["message"]


REQUIRES_URI = f"{NAME} scanning requires {PREFIX}BASE_URI."
INVALID_URI = (
    f"{NAME} scanning is disabled because {PREFIX}BASE_URI is invalid. "
    "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
)
REQUIRES_KEY = f"{NAME} scanning requires {PREFIX}API_KEY."
UNSENDABLE_KEY = f"{NAME} scanning is disabled because {PREFIX}API_KEY contains a character that no HTTP header holds."
INVALID_UUID = f"{NAME} {PREFIX}PROJECT_UUID must be a valid 36-character UUID."
REQUIRES_PROJECT = f"{NAME} scanning requires either {PREFIX}PROJECT_UUID or both PROJECT_NAME and PROJECT_VERSION."


# ported: DependencyTrackVulnerabilityProviderTests.validatesSettingsMasksApiKeyAndNeverLeaksCredentialsOnAuthError
@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        ({}, REQUIRES_URI),
        ({"API_KEY": "eight-ch", "PROJECT_UUID": UUID}, REQUIRES_URI),
        ({"BASE_URI": "dt.internal"}, INVALID_URI),
        ({"BASE_URI": "https://user:canary-pw@dt.internal", "API_KEY": "eight-ch", "PROJECT_UUID": UUID}, INVALID_URI),
        ({"BASE_URI": "http://dt.internal", "API_KEY": "eight-ch", "PROJECT_UUID": UUID}, INVALID_URI),
        ({"BASE_URI": "https://dt.internal"}, REQUIRES_KEY),
        ({"BASE_URI": "https://dt.internal", "PROJECT_UUID": "canary-uuid"}, REQUIRES_KEY),
        ({"BASE_URI": "https://dt.internal", "API_KEY": "canary\r\nX-Evil: 1", "PROJECT_UUID": UUID}, UNSENDABLE_KEY),
        ({"BASE_URI": "https://dt.internal", "API_KEY": "eight-ch", "PROJECT_UUID": "canary-uuid"}, INVALID_UUID),
        (
            {"BASE_URI": "https://dt.internal", "API_KEY": "eight-ch", "PROJECT_UUID": "../canary", "PROJECT_NAME": "a"}
            | {"PROJECT_VERSION": "1"},
            INVALID_UUID,
        ),
        ({"BASE_URI": "https://dt.internal", "API_KEY": "eight-ch"}, REQUIRES_PROJECT),
        ({"BASE_URI": "https://dt.internal", "API_KEY": "eight-ch", "PROJECT_NAME": "canary"}, REQUIRES_PROJECT),
        ({"BASE_URI": "https://dt.internal", "API_KEY": "eight-ch", "PROJECT_VERSION": "1"}, REQUIRES_PROJECT),
    ],
)
def test_a_setting_that_is_missing_or_invalid_is_named(
    settings: dict[str, str],
    reason: str,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_side_effects: SideEffectGuard,
) -> None:
    assert disabled(tmp_state_dir, monkeypatch, **settings) == (False, "DISABLED", reason)
    assert no_side_effects.violations == []


def test_a_report_sends_no_request(
    serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    server = serve(DependencyTrack([items([])], [items([])]))
    values = {"BASE_URI": server.base_uri, "API_KEY": token, "PROJECT_UUID": UUID}
    svc = service(tmp_state_dir, monkeypatch, **{PREFIX + name: value for name, value in values.items()})
    report = svc.report()
    assert report["scanningEnabled"] is True
    assert report["scan"]["scanner"] == NAME
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert server.requests == []


def test_the_key_and_the_base_uri_are_in_no_repr_and_no_warning(token: str) -> None:
    given: dict[str, Any] = {
        "vulnerabilities_dependency_track_api_key": token,
        "vulnerabilities_dependency_track_base_uri": f"ftp://{token}@dt.internal",
    }
    environ = {"SHARPIT_" + name.upper(): value for name, value in given.items()}
    settings = load_settings({}, environ)
    assert getattr(settings, "vulnerabilities_dependency_track_api_key", None) == token
    assert token not in repr(settings)
    assert settings.warnings == (f"Ignoring invalid {PREFIX}BASE_URI value",)


@pytest.mark.parametrize("source", ["install", "environment"])
def test_an_api_key_below_eight_characters_is_invalid(source: str) -> None:
    name, short = "vulnerabilities_dependency_track_api_key", secrets.token_hex(4)[:7]
    given = {name: short}, {PREFIX + "API_KEY": short}
    settings = load_settings(given[0], {}) if source == "install" else load_settings({}, given[1])
    assert settings.vulnerabilities_dependency_track_api_key is None
    assert settings.warnings == (f"Ignoring invalid {PREFIX}API_KEY value",)
    assert load_settings({name: short + "x"}, {}).vulnerabilities_dependency_track_api_key == short + "x"


@pytest.mark.parametrize("given", ["uuid", "number"])
def test_a_project_uuid_that_is_no_text_never_selects_the_project_by_name(given: str) -> None:
    value: object = uuid.UUID(UUID) if given == "uuid" else 7
    named = {f"vulnerabilities_dependency_track_project_{part}": "1" for part in ("name", "version")}
    settings = load_settings({"vulnerabilities_dependency_track_project_uuid": value, **named}, {})
    assert settings.vulnerabilities_dependency_track_project_uuid == (UUID if given == "uuid" else "invalid")


# --- reading a project -----------------------------------------------------------------------------------------------

LOG4J_LIKE: list[dict[str, Any]] = [
    {
        "component": {"name": "jinja2", "version": "2.14.1", "purl": "pkg:pypi/jinja2@2.14.1?type=wheel"},
        "vulnerability": {
            "vulnId": "CVE-2021-44228",
            "source": "NVD",
            "title": "Template RCE",
            "description": "Rendering performs unrestricted lookups.",
            "recommendation": "Upgrade to 2.17.1 or newer.",
            "references": "* [https://example.org/security.html](https://example.org/security.html)",
            "severity": "CRITICAL",
            "cvssV3BaseScore": 10.0,
            "cvssV3Vector": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H",
            "epssScore": 0.943,
            "epssPercentile": 0.999,
            "aliases": [{"cveId": "CVE-2021-44228", "ghsaId": "GHSA-jfh8-c2jp-5v3q"}],
        },
        "analysis": {"isSuppressed": False},
        "attribution": {"analyzerIdentity": "INTERNAL_ANALYZER"},
    },
    {
        "component": {"name": "slf4py", "version": "2.0.16"},
        "vulnerability": {"vulnId": "CVE-2099-0001", "severity": "LOW"},
        "analysis": {"state": "FALSE_POSITIVE", "isSuppressed": True},
    },
]


# ported: DependencyTrackVulnerabilityProviderTests.readsProjectFindingsAndMarksUnuploadedLocalDependenciesAsPartial
def test_reads_project_findings_and_marks_unuploaded_local_dependencies_as_partial(
    serve: Serve, scan: Scan, token: str
) -> None:
    parts = [
        component("pkg:pypi/jinja2@2.14.1?type=wheel", name="jinja2", version="2.14.1"),
        component("pkg:pypi/slf4py@2.0.16?type=wheel", name="slf4py", version="2.0.16"),
    ]
    lookup = items({"uuid": UUID, "name": "orders api", "version": "2.1.0"})
    server = serve(DependencyTrack([items(parts, 2)], [items(LOG4J_LIKE, 2)], lookup))
    packages = (Package("jinja2", "2.14.1", None), Package("slf4py", "2.0.16", None), Package("untracked", "0.1", None))
    report = scan(server, *packages, PROJECT_UUID="", PROJECT_NAME="orders api", PROJECT_VERSION="2.1.0")
    assert [path for _method, path, _headers, _body in server.requests] == [
        "/api/v1/project/lookup?name=orders%20api&version=2.1.0",
        f"/api/v1/component/project/{UUID}?pageNumber=1&pageSize=500",
        f"/api/v1/finding/project/{UUID}?suppressed=false&pageNumber=1&pageSize=200",
    ]
    assert {headers.get("x-api-key") for _method, _path, headers, _body in server.requests} == {token}
    assert report["scan"]["scanner"] == NAME
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but 1 local dependency is not present in the Dependency-Track project BOM."
    )
    assert report["vulnerable"] == 1
    affected = row(report, "jinja2")
    assert affected["highestSeverity"] == "CRITICAL"
    assert affected["assessment"]["detailAssessmentComplete"] is True
    found = affected["vulnerabilities"][0]
    assert found["id"] == "CVE-2021-44228"
    assert found["summary"] == "Template RCE"
    assert found["details"] == (
        "Rendering performs unrestricted lookups.\n\nRecommendation:\nUpgrade to 2.17.1 or newer."
    )
    assert found["cvssVersion"] == "3.1"
    assert found["score"] == 10.0
    assert found["aliases"] == ["GHSA-jfh8-c2jp-5v3q"]
    assert found["references"] == ["https://example.org/security.html"]
    assert found["epssScore"] == 0.943
    assert found["epssPercentile"] == 0.999
    suppressed = row(report, "slf4py")
    assert suppressed["vulnerabilities"] == []
    assert suppressed["assessment"]["detailAssessmentComplete"] is True
    untracked = row(report, "untracked")
    assert untracked["assessment"]["queryComplete"] is True
    assert untracked["assessment"]["detailAssessmentComplete"] is False


def test_reads_what_a_real_server_answered(serve: Serve, scan: Scan) -> None:
    server = serve(DependencyTrack([recorded("components")], [recorded("findings")], recorded("lookup")))
    packages = (
        Package("typing-extensions", "4.12.2", None),
        Package("requests", "2.32.3", None),
        Package("torch", "2.1.0+cu121", None),
    )
    report = scan(server, *packages, PROJECT_UUID="", PROJECT_NAME="sample-app", PROJECT_VERSION="1.0.0")
    assert report["scan"]["message"] == f"Scan completed against {NAME}."
    assert report["scan"]["status"] == "SCANNED"
    assert report["scan"]["packagesScanned"] == 3
    assert ids(report, "typing-extensions") == ["INT-SAMPLE-1"]
    found = row(report, "typing-extensions")["vulnerabilities"][0]
    assert found["score"] == 7.5
    assert found["cvssVersion"] is None  # 4.13.6 sends no vector, so the CVSS version is not known
    assert ids(report, "torch") == []


def test_a_lookup_without_a_project_uuid_sends_nothing_more(serve: Serve, scan: Scan) -> None:
    lookup = items({"uuid": "../../../admin"})
    server = serve(DependencyTrack([items([])], [items([])], lookup))
    report = scan(server, PROJECT_UUID="", PROJECT_NAME="a", PROJECT_VERSION="1")
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{FAILED} project lookup did not return a valid project UUID."
    assert paths(server) == ["/api/v1/project/lookup"]


# --- matching --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("package", "remote"),
    [
        (Package("typing-extensions", "4.12.2", None), component("pkg:pypi/typing-extensions@4.12.2")),
        (Package("typing-extensions", "4.12.2", None), component("pkg:pypi/Typing_Extensions@4.12.2")),
        (Package("zope-interface", "7.2", None), component("pkg:pypi/zope.interface@7.2", name="zope.interface")),
        (Package("foo-bar", "1.0", None), component("pkg:pypi/foo--bar@1.0", name="Foo__Bar", version="1.0")),
        (Package("torch", "2.1.0+cu121", None), component("pkg:pypi/torch@2.1.0%2Bcu121")),
        (Package("torch", "2.1.0+cu121", None), component("pkg:pypi/torch@2.1.0+cu121")),
        (LIB, component("pkg:pypi/lib@1.0.0?file_name=lib-1.0.0-py3-none-any.whl&vcs_url=git@host#src")),
        (LIB, component("PKG:PyPI/lib@1.0")),
        (LIB, component(None, name="Lib", version="1.0.0")),
        (Package("lib", "not a version", None), component(None, name="lib", version="not a version")),
        (Package("zope-interface", "7.2", None), component("pkg:pypi/zope%2Einterface@7.2")),
        (LIB, component("pkg:pypi/lib", name="Lib", version="1.0.0")),
        (LIB, component("pkg:pypi/@1.0.0", name="lib", version="1.0.0")),
        (LIB, component("not a package URL", name="lib", version="1.0.0")),
    ],
    ids=str,
)
def test_a_component_is_the_same_package(package: Package, remote: dict[str, Any], serve: Serve, scan: Scan) -> None:
    affected = {**finding(), "component": remote}
    report = scan(serve(DependencyTrack([items([remote], 1)], [items([affected], 1)])), package)
    assert report["scan"]["status"] == "SCANNED"
    assert ids(report, package.name) == ["CVE-2026-0001"]


@pytest.mark.parametrize(
    "remote",
    [
        component("pkg:npm/lib@1.0.0", name="lib", version="1.0.0"),
        component("pkg:npm/lib", name="lib", version="1.0.0"),
        component("pkg:pypi/other/lib@1.0.0", name="lib", version="1.0.0"),
        component("pkg:pypi/lib"),
        component("pkg:pypi/lib", name="lib", version="1.0.0", group="org.example"),
        component("pkg:pypi/lib@1.0.1", name="lib", version="1.0.0"),
        component("pkg:pypi/lib@" + "9" * 5000),
        component(None, name="lib", version="1.0.0", group="org.example"),
        component(None, name="lib"),
        component(None, version="1.0.0"),
    ],
    ids=lambda remote: str(remote)[:60],
)
def test_a_component_is_not_the_same_package(remote: dict[str, Any], serve: Serve, scan: Scan) -> None:
    affected = {**finding(), "component": remote}
    report = scan(serve(DependencyTrack([items([remote], 1)], [items([affected], 1)])))
    assert report["scan"]["status"] == "PARTIAL"
    assert ids(report) == []


def test_a_package_that_only_a_finding_names_is_in_the_project(serve: Serve, scan: Scan) -> None:
    report = scan(serve(DependencyTrack([items([], 0)], [items([finding()], 1)])))
    assert report["scan"]["status"] == "SCANNED"
    assert row(report)["assessment"]["detailAssessmentComplete"] is True


def test_a_project_without_a_local_package_is_partial_with_the_count(serve: Serve, scan: Scan) -> None:
    server = serve(DependencyTrack([items([component("pkg:maven/org.example/lib@1.0.0")], 1)], [items([], 0)]))
    report = scan(server, LIB, Package("other", "2.0", None))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but 2 local dependencies are not present in the Dependency-Track project BOM."
    )
    assert row(report)["assessment"]["detailAssessmentComplete"] is False


# --- limits ----------------------------------------------------------------------------------------------------------

CUT = "the project's components or findings were not read in full"
FULL_PAGE = [component(f"pkg:pypi/other-{n}@1") for n in range(500)]


# without a usable count, only a page with nothing new shows that the list has ended;
# a numeric count below the received items still reads the remaining pages and reports PARTIAL
@pytest.mark.parametrize(
    ("total", "requests", "status"),
    [
        (501, 3, "SCANNED"),
        (None, 4, "SCANNED"),
        ("0", 4, "PARTIAL"),
        ("3", 4, "PARTIAL"),
        ("-1", 4, "SCANNED"),
        ("many", 4, "SCANNED"),
    ],
)
def test_a_second_component_page_is_read_whatever_the_first_total_says(
    total: object, requests: int, status: str, serve: Serve, scan: Scan
) -> None:
    pages = [items(FULL_PAGE, total), items([component()], total)]
    server = serve(DependencyTrack(pages, [items([], 0)]))
    report = scan(server)
    assert report["scan"]["status"] == status
    assert len(server.requests) == requests


@pytest.mark.parametrize("total", [500, 900, None])
def test_a_repeated_component_page_is_no_more_data(total: object, serve: Serve, scan: Scan) -> None:
    page = [component(), *FULL_PAGE[1:]]
    server = serve(DependencyTrack([items(page, total)], [items([], 0)]))
    report = scan(server)
    assert report["scan"]["status"] == ("SCANNED" if total == 500 else "PARTIAL")
    assert row(report)["assessment"]["queryComplete"] is (total == 500)
    assert len(server.requests) == (2 if total == 500 else 3)


def test_a_short_component_page_below_the_total_is_cut(serve: Serve, scan: Scan) -> None:
    server = serve(DependencyTrack([items([component()], 620), items([], 620)], [items([], 0)]))
    report = scan(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"Scan completed against {NAME}, but {CUT}."
    assert row(report)["assessment"]["queryComplete"] is False


def test_twenty_component_pages_are_read(serve: Serve, scan: Scan) -> None:
    pages = [items([component(f"pkg:pypi/p{page}-{n}@1") for n in range(500)]) for page in range(30)]
    server = serve(DependencyTrack(pages, [items([], 0)]))
    report = scan(server)
    assert paths(server).count(f"/api/v1/component/project/{UUID}") == 20
    assert report["scan"]["status"] == "PARTIAL"
    assert CUT in report["scan"]["message"]
    assert "not present" not in report["scan"]["message"]  # the package may be on a page that was not read


def test_findings_are_read_once_although_a_server_repeats_its_pages(serve: Serve, scan: Scan) -> None:
    listed = [finding(f"CVE-2026-{n:04}") for n in range(150)] + [
        finding(f"CVE-2026-{n:04}", "pkg:pypi/other@1") for n in range(100)
    ]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, 250)]))
    report = scan(server, limits={"MAX_ADVISORIES": "1000"})
    assert paths(server).count(f"/api/v1/finding/project/{UUID}") == 1
    assert report["scan"]["status"] == "SCANNED"
    assert len(ids(report)) == 150


@pytest.mark.parametrize(
    ("count", "total", "cause"),
    [
        (200, 250, ""),
        (200, None, ""),
        (200, "0", " (the server returned more items than its count)"),
        (3, 4, ""),
    ],
)
def test_a_cut_finding_list_is_partial(count: int, total: object, cause: str, serve: Serve, scan: Scan) -> None:
    listed = [finding(f"CVE-2026-{n:04}") for n in range(count)]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, total)]))
    report = scan(server, limits={"MAX_ADVISORIES": "1000"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"Scan completed against {NAME}, but {CUT}{cause}."
    assert row(report)["assessment"]["queryComplete"] is False


@pytest.mark.parametrize("kind", ["component", "finding"])
def test_an_answer_above_five_mebibytes_is_partial(kind: str, serve: Serve, scan: Scan) -> None:
    large = reply(b'["' + b"x" * (5 * 1024 * 1024) + b'"]')
    dt = DependencyTrack([items([component()], 1)], [items([finding()], 1)])
    dt.pages[kind] = [large]
    report = scan(serve(dt))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but {CUT} (an answer was larger than 5242880 bytes)."
    )
    assert row(report)["assessment"]["queryComplete"] is False
    assert ids(report) == (["CVE-2026-0001"] if kind == "component" else [])


def many(count: int, first: int = 0) -> list[dict[str, Any]]:
    return [finding(f"CVE-2026-{n:04}") for n in range(first, first + count)]


@pytest.mark.parametrize("size", [200, 100])
@pytest.mark.parametrize("total", [450, None])
def test_every_finding_page_is_read(total: object, size: int, serve: Serve, scan: Scan) -> None:
    pages = [items(many(min(size, 450 - first), first), total) for first in range(0, 450, size)]
    server = serve(DependencyTrack([items([component()], 1)], [*pages, items([], total)]))
    report = scan(server, limits={"MAX_ADVISORIES": "1000"})
    assert report["scan"]["status"] == "SCANNED"
    assert len(ids(report)) == 450


def test_a_finding_page_that_repeats_in_another_order_is_no_more_data(serve: Serve, scan: Scan) -> None:
    server = serve(DependencyTrack([items([component()], 1)], [items(many(150), 300), items(many(150)[::-1], 300)]))
    report = scan(server, limits={"MAX_ADVISORIES": "1000"})
    assert report["scan"]["status"] == "PARTIAL"
    assert CUT in report["scan"]["message"]
    assert len(server.requests) == 3


@pytest.mark.parametrize("kind", ["component", "finding"])
def test_a_count_that_changes_between_two_pages_is_partial(kind: str, serve: Serve, scan: Scan) -> None:
    dt = DependencyTrack([items([component()], 1)], [items([], 0)])
    first, second = (FULL_PAGE, [component()]) if kind == "component" else (many(200), many(199, 201))
    received = len(first) + len(second)
    dt.pages[kind] = [items(first, received + 1), items(second, received)]
    report = scan(serve(dt), limits={"MAX_ADVISORIES": "1000"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but {CUT} (the server's count changed between two pages)."
    )


@pytest.mark.parametrize("kind", ["component", "finding"])
def test_more_items_than_total_count_is_partial_with_cause(kind: str, serve: Serve, scan: Scan) -> None:
    dt = DependencyTrack([items([component()], 1)], [items([], 0)])
    two = (
        [component(), component("pkg:pypi/other@1.0.0")]
        if kind == "component"
        else [finding("CVE-2026-0001"), finding("CVE-2026-0002")]
    )
    dt.pages[kind] = [items(two, 1), items([], 1)]
    server = serve(dt)
    report = scan(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert row(report)["assessment"]["queryComplete"] is False
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but {CUT} (the server returned more items than its count)."
    )


def test_an_active_finding_of_a_later_page_wins_over_a_suppressed_one(serve: Serve, scan: Scan) -> None:
    muted = finding("INT-1", analysis={"isSuppressed": True})
    pages = [items([muted], 2), items([finding("INT-1")], 2)]
    report = scan(serve(DependencyTrack([items([component()], 1)], pages)), INCLUDE_SUPPRESSED="true")
    assert ids(report) == ["INT-1"]
    assert only(report)["details"] is None


def test_no_more_than_twenty_finding_pages_are_read(serve: Serve, scan: Scan) -> None:
    pages = [items(many(5, 5 * page), 1000) for page in range(30)]
    server = serve(DependencyTrack([items([component()], 1)], pages))
    report = scan(server, limits={"MAX_ADVISORIES": "1000"})
    assert paths(server).count(f"/api/v1/finding/project/{UUID}") == 20
    assert report["scan"]["status"] == "PARTIAL"
    assert len(ids(report)) == 100


def test_no_finding_page_is_read_after_the_advisory_limit(serve: Serve, scan: Scan) -> None:
    pages = [items(many(200, 200 * page), 600) for page in range(3)]
    server = serve(DependencyTrack([items([component()], 1)], pages))
    report = scan(server, limits={"MAX_ADVISORIES": "100"})
    assert paths(server).count(f"/api/v1/finding/project/{UUID}") == 1
    assert report["scan"]["message"].endswith("but configured package or advisory limits were applied.")
    assert len(ids(report)) == 100


def test_the_findings_read_before_the_deadline_are_shown(serve: Serve, scan: Scan) -> None:
    def late(_handler: BaseHTTPRequestHandler) -> None:
        time.sleep(3)

    server = serve(DependencyTrack([items([component()], 1)], [items(many(200), 250), late]))
    report = scan(server, limits={"SCAN_TIMEOUT": "2s", "MAX_ADVISORIES": "1000"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (f"Scan completed against {NAME}, but the scan deadline was reached; {CUT}.")
    assert len(ids(report)) == 200


def test_the_advisory_limit_is_partial(serve: Serve, scan: Scan) -> None:
    listed = [finding(f"CVE-2026-000{n}") for n in range(3)]
    dt = DependencyTrack([items([component()], 1)], [items(listed, 3)])
    exact = scan(serve(dt), limits={"MAX_ADVISORIES": "3"})
    capped = scan(serve(dt), limits={"MAX_ADVISORIES": "2"})
    assert exact["scan"]["status"] == "SCANNED"
    assert capped["scan"]["status"] == "PARTIAL"
    assert capped["scan"]["message"] == (
        f"Scan completed against {NAME}, but configured package or advisory limits were applied."
    )
    assert len(ids(capped)) == 2
    assert row(capped)["assessment"]["detailAssessmentComplete"] is False


def test_the_advisory_limit_leaves_out_a_suppressed_finding_first(serve: Serve, scan: Scan) -> None:
    listed = [finding("INT-1", analysis={"isSuppressed": True}), finding("INT-2")]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, 2)]))
    assert ids(scan(server, limits={"MAX_ADVISORIES": "1"}, INCLUDE_SUPPRESSED="true")) == ["INT-2"]


def test_the_package_limit_is_partial(serve: Serve, scan: Scan) -> None:
    server = serve(DependencyTrack([items([component()], 1)], [items([], 0)]))
    report = scan(server, LIB, Package("other", "2", None), limits={"MAX_PACKAGES": "1"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but configured package or advisory limits were applied."
    )
    assert "not present" not in report["scan"]["message"]  # "other" was not compared, so nothing is known about it
    assert report["scan"]["packagesScanned"] == 1
    assert row(report)["assessment"]["detailAssessmentComplete"] is True
    assert row(report, "other")["assessment"]["queryComplete"] is False


def test_twenty_aliases_are_kept_the_cve_first(serve: Serve, scan: Scan) -> None:
    aliases = [{"snykId": f"SNYK-{n}"} for n in range(30)] + ["GHSA-aaaa-bbbb-cccc", {"cveId": "CVE-2026-9999"}]
    listed = [finding("INT-1", vulnerability={"aliases": aliases}, attribution={"alternateIdentifier": "ALT-1"})]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)])))
    shown = only(report).get("aliases", [])
    assert len(shown) == 20
    assert shown[:3] == ["CVE-2026-9999", "GHSA-aaaa-bbbb-cccc", "SNYK-0"]


def test_the_aliases_kept_to_compare_advisories_are_limited() -> None:
    listed = finding(vulnerability={"aliases": [f"SNYK-{n}" for n in range(600)]})
    found = read_findings([[listed]], False, 10).by_package[("lib", "1")]["CVE-2026-0001"]
    assert len(found.raw_aliases) == 500


def test_a_long_alias_list_is_read_in_linear_time() -> None:
    aliases = [""] * (512 * 1024 // 4)  # 512 KiB of JSON
    listed = finding(vulnerability={"aliases": [*aliases, "GHSA-aaaa-bbbb-cccc"]})
    started = time.perf_counter()
    found = read_findings([[listed]], False, 10).by_package[("lib", "1")]["CVE-2026-0001"]
    assert time.perf_counter() - started < 1.0
    assert found.aliases == ["GHSA-aaaa-bbbb-cccc"]


# --- what the server repeats ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("before", [150, 170, 190, 199])
@pytest.mark.parametrize("split", ["", ")", "\\"])
def test_a_key_that_the_server_repeats_is_shown_in_no_part(
    split: str, before: int, serve: Serve, scan: Scan, token: str
) -> None:
    key = token[:24] + split + token[24:]
    texts = {"description": "x" * before + key, "references": f"https://example.org/?k={key}&n=1 <{key}>"}
    listed = [finding(f"INT-{key.upper()}", vulnerability=texts, attribution={"referenceUrl": f"https://e.org/{key}"})]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)])), API_KEY=key)
    shown = json.dumps(report).lower()
    assert len(row(report)["vulnerabilities"]) == 1
    assert [key[at : at + 8] for at in range(len(key) - 7) if json.dumps(key[at : at + 8])[1:-1] in shown] == []


def test_a_lone_surrogate_is_replaced(serve: Serve, scan: Scan) -> None:
    lone = chr(0xD800)
    texts = {"title": f"a{lone}b", "description": f"{lone}", "references": f"https://example.org/{lone}"}
    listed = [finding("CVE-2026-0001", vulnerability=texts)]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)])))
    assert ascii(only(report).get("summary")) == ascii("a\ufffdb")  # ascii: a worker cannot send a surrogate
    assert "\\ud800" not in json.dumps(report)


# --- findings --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("unreadable", [finding(None), finding(" "), "text", None, {"vulnerability": {"vulnId": "X"}}])
def test_a_finding_that_cannot_be_read_never_looks_clean(unreadable: object, serve: Serve, scan: Scan) -> None:
    report = scan(serve(DependencyTrack([items([component()], 1)], [items([unreadable], 1)])))
    assert report["scan"]["status"] == "PARTIAL"
    assert CUT in report["scan"]["message"]
    assert row(report)["assessment"]["queryComplete"] is False


@pytest.mark.parametrize(
    "remote",
    [component("pkg:pypi/lib", name="lib"), component("pkg:pypi/lib", group="a"), component(None, name="lib")],
    ids=str,
)
def test_a_finding_without_a_version_is_partial(remote: dict[str, Any], serve: Serve, scan: Scan) -> None:
    listed = [{**finding(), "component": remote}]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)])))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"Scan completed against {NAME}, but {CUT} (a finding has no package, version or advisory id)."
    )


@pytest.mark.parametrize(
    "remote", [component("pkg:npm/lib"), component(None, name="lib", group="org.example")], ids=str
)
def test_a_finding_of_another_ecosystem_without_a_version_is_left_out(
    remote: dict[str, Any], serve: Serve, scan: Scan
) -> None:
    listed = [{**finding(), "component": remote}]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)])))
    assert report["scan"]["status"] == "SCANNED"


def test_one_advisory_of_two_equal_components_is_listed_once_the_active_one(serve: Serve, scan: Scan) -> None:
    muted = finding("INT-1", analysis={"isSuppressed": True, "state": "NOT_AFFECTED"})
    listed = [muted, finding("INT-1"), finding("INT-1", "pkg:pypi/Lib@1.0")]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, 3)]))
    report = scan(server, INCLUDE_SUPPRESSED="true")
    assert ids(report) == ["INT-1"]
    assert only(report)["details"] is None


@pytest.mark.parametrize(
    ("analysis", "details"),
    [
        ({"isSuppressed": True, "state": "NOT_AFFECTED"}, "[Suppressed in Dependency-Track: NOT_AFFECTED]\n\nText"),
        ({"isSuppressed": True}, "[Suppressed in Dependency-Track]\n\nText"),
        ({"isSuppressed": True, "state": "NEW_STATE"}, "[Suppressed in Dependency-Track: unknown]\n\nText"),
        ({"isSuppressed": False, "state": "IN_TRIAGE"}, "Dependency-Track analysis: IN_TRIAGE\n\nText"),
        ({"isSuppressed": False, "state": "NEW_STATE"}, "Dependency-Track analysis: unknown\n\nText"),
        ({"isSuppressed": False}, "Text"),
        (None, "Text"),
    ],
)
def test_the_analysis_is_shown_with_include_suppressed(
    analysis: object, details: str, serve: Serve, scan: Scan
) -> None:
    listed = [finding(analysis=analysis, vulnerability={"description": "Text"})]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, 1)]))
    report = scan(server, INCLUDE_SUPPRESSED="true")
    assert only(report).get("details") == details
    assert "suppressed=true" in server.requests[-1][1]


def test_a_suppressed_finding_that_the_server_sends_is_left_out(serve: Serve, scan: Scan) -> None:
    listed = [finding(analysis={"isSuppressed": True}), finding("CVE-2026-0002")]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 2)])))
    assert ids(report) == ["CVE-2026-0002"]
    assert report["scan"]["status"] == "SCANNED"


V4 = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"
V3 = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"severity": "HIGH", "cvssV4Vector": V4, "cvssV3Vector": V3}, ("HIGH", 9.3, "4.0")),
        ({"severity": None, "cvssV3Vector": V3}, ("HIGH", 7.5, "3.1")),
        ({"severity": "UNASSIGNED", "cvssV4Score": 4.2, "cvssV3BaseScore": 9.9}, ("MEDIUM", 4.2, None)),
        ({"severity": "unassigned", "cvssV3BaseScore": "9.9"}, ("CRITICAL", 9.9, None)),
        ({"severity": "INFO"}, ("NONE", None, None)),
        ({"severity": " low ", "cvssV3BaseScore": 11}, ("LOW", None, None)),
        ({"severity": None, "cvssV3BaseScore": True}, ("UNKNOWN", None, None)),
        ({"severity": None, "cvssV3BaseScore": float("nan")}, ("UNKNOWN", None, None)),
        ({"severity": None, "cvssV3BaseScore": 10**400}, ("UNKNOWN", None, None)),
        ({"severity": None, "cvssV3BaseScore": "high"}, ("UNKNOWN", None, None)),
        ({"severity": ["HIGH"]}, ("UNKNOWN", None, None)),
    ],
)
def test_severity_and_score(fields: dict[str, Any], expected: tuple[object, ...], serve: Serve, scan: Scan) -> None:
    listed = [finding(vulnerability=fields)]
    found = only(scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)]))))
    shown = (found.get("severity"), found.get("score"), found.get("cvssVersion"))
    assert shown == expected


@pytest.mark.parametrize(
    ("fields", "summary"),
    [
        ({"title": " A ", "subtitle": "B", "description": "C"}, "A"),
        ({"subtitle": "B", "description": "C"}, "B"),
        ({"description": "First line\nsecond"}, "First line"),
        ({"description": "x" * 201}, "x" * 200 + "..."),
        ({}, "CVE-2026-0001"),
    ],
)
def test_the_summary_falls_back(fields: dict[str, Any], summary: str, serve: Serve, scan: Scan) -> None:
    listed = [finding(vulnerability=fields)]
    found = only(scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 1)]))))
    assert found.get("summary") == summary


def test_references_come_from_the_attribution_and_the_text(serve: Serve, scan: Scan) -> None:
    text = "* [a](https://example.org/a)\n" + "\n".join(f"<https://example.org/{n}>" for n in range(30))
    listed = [
        finding(vulnerability={"references": text}, attribution={"referenceUrl": "https://example.org/first"}),
        finding("CVE-2026-0002", attribution={"referenceUrl": "javascript:alert(1)"}),
    ]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 2)])))
    shown = [found["references"] for found in row(report)["vulnerabilities"]]
    assert [len(urls) for urls in shown] == [20, 0]
    assert shown[0][:3] == ["https://example.org/first", "https://example.org/a", "https://example.org/0"]


def test_attribution_reference_url_uses_http_or_https_scheme_case_insensitively(serve: Serve, scan: Scan) -> None:
    listed = [
        finding("CVE-2026-0001", attribution={"referenceUrl": "http:not-a-url"}),
        finding("CVE-2026-0002", attribution={"referenceUrl": "HTTPS://example.com/advisory"}),
    ]
    report = scan(serve(DependencyTrack([items([component()], 1)], [items(listed, 2)])))
    by_id = {found["id"]: found["references"] for found in row(report)["vulnerabilities"]}
    assert by_id["CVE-2026-0001"] == []
    assert by_id["CVE-2026-0002"] == ["HTTPS://example.com/advisory"]


# --- EPSS ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("enabled", "asked", "score"), [("", [], 0.2), ("true", ["CVE-2026-0001"], 0.7)])
def test_epss_values_are_the_servers_unless_epss_is_enabled(
    enabled: str, asked: list[str], score: float, serve: Serve, scan: Scan, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def scores(_self: EpssClient, cves: list[str], _deadline: object) -> EpssResult:
        calls.extend(cves)
        return EpssResult(dict.fromkeys(cves, (0.7, 0.8)), False)

    monkeypatch.setattr(EpssClient, "scores", scores)
    listed = [finding(vulnerability={"epssScore": 0.2, "epssPercentile": 1.5})]
    server = serve(DependencyTrack([items([component()], 1)], [items(listed, 1)]))
    report = scan(server, limits={"EPSS_ENABLED": enabled})
    assert calls == asked
    assert only(report).get("epssScore") == score
    assert only(report)["epssPercentile"] == (0.8 if enabled else None)


# --- failures --------------------------------------------------------------------------------------------------------

CAUSES = {
    401: f"authentication failed; check {PREFIX}API_KEY",
    403: "API key lacks required permissions such as VIEW_PORTFOLIO / VIEW_VULNERABILITY",
    404: "the project was not found in Dependency-Track; check the project settings and the base URI",
    429: "rate limit exceeded",
}


# ported: DependencyTrackVulnerabilityProviderTests.validatesSettingsMasksApiKeyAndNeverLeaksCredentialsOnAuthError
@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
@pytest.mark.parametrize("step", ["project lookup", "project components lookup", "project findings lookup"])
def test_a_refusal_is_a_fixed_text(status: int, step: str, serve: Serve, scan: Scan, token: str) -> None:
    refusal = reply(f"No project canary-name for {token}".encode(), status)
    dt = DependencyTrack([items([component()], 1)], [items([], 0)], items({"uuid": UUID}))
    if step == "project lookup":
        dt.lookup = refusal
    else:
        dt.pages["component" if "components" in step else "finding"] = [refusal]
    report = scan(serve(dt), PROJECT_UUID="", PROJECT_NAME="canary-name", PROJECT_VERSION="9.8.7")
    cause = f" ({CAUSES[status]})" if status in CAUSES else ""
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{FAILED} {step} returned HTTP {status}{cause}."
    assert ids(report) == []


def test_a_redirect_with_the_key_is_refused(serve: Serve, scan: Scan, token: str) -> None:
    second = serve(reply(b"[]"))
    server = serve(reply(b"", 302, Location=f"{second.base_uri}/?key={token}"))
    report = scan(server)
    assert second.requests == []
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"].startswith(f"{FAILED} project components lookup was redirected (HTTP 302).")


def test_a_scan_past_its_deadline_is_an_error(serve: Serve, scan: Scan) -> None:
    def late(handler: BaseHTTPRequestHandler) -> None:
        time.sleep(0.6)
        items([], 0)(handler)

    report = scan(serve(late), limits={"SCAN_TIMEOUT": "200ms"})
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == (
        f"{FAILED} project components lookup was cut short: the scan deadline was reached."
    )
