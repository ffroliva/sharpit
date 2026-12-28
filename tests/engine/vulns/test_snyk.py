"""Snyk (BootUI ``SnykVulnerabilityProviderTests``).

Every case starts from ``SHARPIT_*`` values and ends at the rendered report, against a loopback server. The answers
follow Snyk's OpenAPI document and its page about the package issues API; none was recorded from a real account.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler
from importlib.metadata import distributions
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

from conftest import SideEffectGuard
from sharpit.engine.collectors.vulns import snyk as snyk_module
from sharpit.engine.collectors.vulns.inventory import Package, read_inventory
from vulns.loopback import Serve, reply
from vulns.nexusiq import CVSS3, CVSS4, Scan, ids, only, row
from vulns.surfaces import EXPOSURES, CheckSurfaces

NAME = "Snyk"
PREFIX = "SHARPIT_VULNERABILITIES_SNYK_"
ORG = "f16c31b5-6129-4571-add8-d589da9be524"
LIB, OTHER = Package("lib", "1.0.0", None), Package("other", "2.0", None)
DONE = f"Scan completed against {NAME}"
QUERY = f"{NAME} package issues query"
CUT = f"{DONE}, but some package issue pages were truncated. {QUERY}"
UNFOLLOWED = f"{QUERY} returned a link to a next page that sharpit does not follow."


class SnykScan(Scan):
    prefix, provider = PREFIX, "snyk"
    login = {"TOKEN": "snyk-token-1", "ORG_ID": ORG}


@pytest.fixture
def scan(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> SnykScan:
    return SnykScan(tmp_state_dir, monkeypatch)


def issue(identifier: str = "SNYK-PYTHON-LIB-1", **attributes: Any) -> dict[str, Any]:
    return {"id": identifier, "type": "issue", "attributes": {"title": f"About {identifier}", **attributes}}


def package(name: str = "lib", version: str = "1.0.0", kind: str = "pypi") -> dict[str, Any]:
    return {"name": name, "version": version, "type": kind, "url": f"pkg:{kind}/{name}@{version}"}


def answer(*issues: object, name: str = "lib", version: str = "1.0.0", link: object = None) -> dict[str, Any]:
    links = {} if link is None else {"next": link}
    return {
        "jsonapi": {"version": "1.0"},
        "data": list(issues),
        "links": links,
        "meta": {"package": package(name, version)},
    }


def coordinates(upgrade: object, *packages: dict[str, Any]) -> list[dict[str, Any]]:
    named = [{"resource_path": "[,2.0)"}, *({"package": entry} for entry in packages)]
    return [
        {"remedies": [{"type": "indeterminate", "details": {"upgrade_package": upgrade}}], "representations": named}
    ]


def issues_path(name: str = "lib", version: str = "1.0.0", root: str = "/rest") -> str:
    return f"{root}/orgs/{ORG}/packages/{quote(f'pkg:pypi/{name}@{version}', safe='')}/issues"


def installed(tmp_path: Path, *specs: tuple[str, str]) -> tuple[Package, ...]:
    for index, (name, version) in enumerate(specs):
        info = tmp_path / f"dist-{index}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    return tuple(read_inventory(lambda: distributions(path=[str(tmp_path)])).packages)


class Snyk:
    """Answers the ``offset`` of a package's issues with that entry of ``pages[name]``, and HTTP 404 without one."""

    def __init__(self, **pages: Any) -> None:
        self.pages = pages

    def __call__(self, handler: BaseHTTPRequestHandler) -> None:
        parts = urlsplit(handler.path)
        name = unquote(parts.path.split("/")[-2]).removeprefix("pkg:pypi/").partition("@")[0]
        pages = self.pages.get(name, [])
        offset = int(parse_qs(parts.query).get("offset", ["0"])[0])
        body = pages[offset] if offset < len(pages) else None
        reply(json.dumps(body).encode(), 404 if body is None else 200)(handler)


# --- settings --------------------------------------------------------------------------------------------------------

RULE = "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
VERSION = (
    f"is disabled because {PREFIX}API_VERSION is not a date such as 2026-09-09, with ~beta after it for a beta version."
)
NO_UUID = f"requires a valid 36-character UUID in {PREFIX}ORG_ID."
NO_TOKEN = f"requires {PREFIX}TOKEN. Snyk limits its REST API to Enterprise plans."


# ported: SnykVulnerabilityProviderTests.explainsEnterprisePlanOn403RefusesCrossOriginNextLinksAndMasksToken
@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"BASE_URI": "https://canary:pw@api.snyk.io"}, f"is disabled because {PREFIX}BASE_URI is invalid. {RULE}"),
        (
            {"BASE_URI": "http://api.snyk.io/rest", "TOKEN": ""},
            f"is disabled because {PREFIX}BASE_URI is invalid. {RULE}",
        ),
        ({"TOKEN": ""}, NO_TOKEN),
        ({"TOKEN": "canary"}, NO_TOKEN),
        (
            {"TOKEN": "canary\r\nX-Evil: 1"},
            f"is disabled because {PREFIX}TOKEN contains a character that no HTTP header holds.",
        ),
        ({"ORG_ID": ""}, NO_UUID),
        ({"ORG_ID": "not-a-uuid"}, NO_UUID),
        ({"ORG_ID": f"{ORG}/.."}, NO_UUID),
        ({"API_VERSION": "latest"}, VERSION),
        ({"API_VERSION": "2026-13-01"}, VERSION),
        ({"API_VERSION": "2026-09-09&limit=1"}, VERSION),
        ({"API_VERSION": "2026-09-09~experimental"}, VERSION),
    ],
)
def test_a_setting_that_is_missing_or_invalid_is_named(
    changed: dict[str, str], reason: str, scan: SnykScan, no_side_effects: SideEffectGuard
) -> None:
    refused = scan.service(**changed).scan()
    assert refused["scanningEnabled"] is False
    assert refused["scan"]["message"] == f"{NAME} scanning {reason}"
    assert refused["scan"]["status"] == "DISABLED"
    assert no_side_effects.violations == []


@pytest.mark.parametrize("version", ["", "2024-10-15", "2024-10-15~beta"])
def test_a_report_sends_no_request_and_the_public_address_is_the_default(
    version: str, scan: SnykScan, no_side_effects: SideEffectGuard
) -> None:
    report = scan.service(API_VERSION=version).report()
    assert report["scanningEnabled"] is True
    assert report["scan"]["scanner"] == NAME
    assert no_side_effects.violations == []


def test_epss_needs_its_own_switch(scan: SnykScan) -> None:
    assert scan.service().provider.public_network_default is False


# --- reading a server ------------------------------------------------------------------------------------------------

DJANGO = issue(
    "SNYK-PYTHON-DJANGO-7642790",
    title="Denial of Service (DoS)",
    description="Affected versions are vulnerable through very large inputs.",
    effective_severity_level="high",
    problems=[
        {"id": "CVE-2024-41990", "source": "CVE", "url": "https://nvd.nist.gov/vuln/detail/CVE-2024-41990"},
        {"id": "GHSA-795c-9xpc-xw6g", "source": "GHSA"},
        {"id": "CWE-400", "source": "CWE"},
    ],
    severities=[
        {"type": "secondary", "source": "NVD", "level": "high", "score": 7.5, "vector": CVSS3},
        {"type": "primary", "source": "Snyk", "level": "high", "score": 9.3, "vector": CVSS4},
    ],
    coordinates=coordinates("4.2.15,5.0.8", package("django", "4.2.1")),
    slots={"references": [{"title": "Release", "url": "https://www.djangoproject.com/weblog/2024/aug/06/"}]},
)
DJANGO_TWO = issue("SNYK-PYTHON-DJANGO-9999999", problems=[{"id": "CVE-2024-41990", "source": "CVE"}])


# ported: SnykVulnerabilityProviderTests.queriesEncodedMavenPurlPaginatesLinksAndParsesOpenApiV3Issues
def test_reads_the_pages_of_each_package(serve: Serve, scan: SnykScan) -> None:
    link = {"href": f"{issues_path('django', '4.2.1')}?version=2026-09-09&offset=1"}
    pages = [
        answer(DJANGO, name="django", version="4.2.1", link=link),
        answer(DJANGO_TWO, name="django", version="4.2.1"),
    ]
    server = serve(Snyk(django=pages, asgiref=[answer(name="asgiref", version="3.7")]))
    packages = (Package("Django", "4.2.1", None), Package("asgiref", "3.7", None))
    report = scan(server, *packages, BASE_URI=f"{server.base_uri}/rest")
    assert report["scan"]["message"] == f"{DONE}."
    assert report["scan"]["status"] == "SCANNED"
    assert report["scan"]["packagesScanned"] == 2
    assert report["vulnerable"] == 1
    assert report["scan"]["vulnerabilitiesFound"] == 1  # the two issues share their CVE
    assert sorted(path for _method, path, _headers, _body in server.requests) == [
        f"{issues_path('asgiref', '3.7')}?version=2026-09-09&limit=1000",
        f"{issues_path('django', '4.2.1')}?version=2026-09-09&limit=1000",
        f"{issues_path('django', '4.2.1')}?version=2026-09-09&offset=1",
    ]
    headers = server.requests[0][2]
    assert headers["authorization"] == "token snyk-token-1"
    assert headers["accept"] == "application/vnd.api+json, application/json"
    affected = row(report, "Django")
    assert affected["highestSeverity"] == "HIGH"
    assert affected["assessment"]["detailAssessmentComplete"] is True
    found = {entry["id"]: entry for entry in affected["vulnerabilities"]}
    assert set(found) == {"SNYK-PYTHON-DJANGO-7642790", "SNYK-PYTHON-DJANGO-9999999"}
    first = found["SNYK-PYTHON-DJANGO-7642790"]
    assert (first["cvssVersion"], first["score"]) == ("4.0", 9.3)
    assert (first["summary"], first["details"]) == (
        "Denial of Service (DoS)",
        "Affected versions are vulnerable through very large inputs.",
    )
    assert first["aliases"] == ["CVE-2024-41990", "GHSA-795c-9xpc-xw6g"]
    assert (first["fixedVersions"], first["fixAvailable"]) == (["4.2.15", "5.0.8"], True)
    assert first["references"] == [
        "https://security.snyk.io/vuln/SNYK-PYTHON-DJANGO-7642790",
        "https://nvd.nist.gov/vuln/detail/CVE-2024-41990",
        "https://www.djangoproject.com/weblog/2024/aug/06/",
    ]
    assert row(report, "asgiref")["assessment"]["detailAssessmentComplete"] is True


@pytest.mark.parametrize(
    ("name", "version", "segment", "returned"),
    [
        ("torch", "2.1.0+cu121", "pkg%3Apypi%2Ftorch%402.1.0%2Bcu121", "torch"),
        ("torch", "1!2.0", "pkg%3Apypi%2Ftorch%401%212.0", "torch"),
        ("Typing_Extensions", "4.0", "pkg%3Apypi%2Ftyping-extensions%404.0", "typing-extensions"),
        ("zope.interface", "7.2", "pkg%3Apypi%2Fzope.interface%407.2", "zope.interface"),
        ("zope.interface", "7.2", "pkg%3Apypi%2Fzope.interface%407.2", "zope-interface"),
    ],
)
def test_the_package_url_is_one_segment_encoded_once(
    name: str, version: str, segment: str, returned: str, serve: Serve, scan: SnykScan, tmp_path: Path
) -> None:
    server = serve(reply(json.dumps(answer(name=returned, version=version)).encode()))
    packages = installed(tmp_path, (name, version))
    report = scan(server, *packages)
    assert urlsplit(server.requests[0][1]).path == f"/rest/orgs/{ORG}/packages/{segment}/issues"
    assert report["scan"]["status"] == "SCANNED"
    assert row(report, packages[0].name)["assessment"]["queryComplete"] is True


def test_a_base_path_of_its_own_is_kept(serve: Serve, scan: SnykScan) -> None:
    server = serve(Snyk(lib=[answer()]))
    scan(server, BASE_URI=f"{server.base_uri}/gateway/snyk")
    assert urlsplit(server.requests[0][1]).path == issues_path(root="/gateway/snyk")


# --- the next page ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "link",
    [
        "{rest}?offset=1",
        "{plain}?offset=1",
        "{base}{rest}?offset=1",
        {"href": "{plain}?offset=1", "meta": {}},
        "{lower_hex}?offset=1",
    ],
    ids=["from the host", "from the root", "absolute", "object", "lowercase percent-encoding"],
)
def test_a_link_to_the_same_issues_is_followed(link: Any, serve: Serve, scan: SnykScan) -> None:
    snyk = Snyk()
    server = serve(snyk)
    rest = issues_path()
    forms = {
        "rest": rest,
        "plain": issues_path(root=""),
        "base": server.base_uri,
        "lower_hex": rest.replace("%3A", "%3a").replace("%2F", "%2f").replace("%40", "%40"),
    }
    shown = {**link, "href": link["href"].format(**forms)} if isinstance(link, dict) else link.format(**forms)
    snyk.pages = {"lib": [answer(issue("A-1"), link=shown), answer(issue("A-2"))]}
    report = scan(server)
    assert report["scan"]["status"] == "SCANNED"
    assert ids(report) == ["A-1", "A-2"]


@pytest.mark.parametrize(
    ("configured_org", "link_org"),
    [(ORG.upper(), ORG.lower()), (ORG.lower(), ORG.upper())],
    ids=["configured upper link lower", "configured lower link upper"],
)
def test_a_next_link_with_organization_id_in_another_case_is_followed(
    configured_org: str, link_org: str, serve: Serve, scan: SnykScan
) -> None:
    link = f"{issues_path().replace(ORG, link_org)}?offset=1"
    server = serve(Snyk(lib=[answer(issue("A-1"), link=link), answer(issue("A-2"))]))
    report = scan(server, ORG_ID=configured_org)
    assert report["scan"]["status"] == "SCANNED"
    assert ids(report) == ["A-1", "A-2"]


def test_a_next_link_with_package_name_in_another_case_is_refused(serve: Serve, scan: SnykScan) -> None:
    link = f"{issues_path('LIB')}?offset=1"
    server = serve(Snyk(lib=[answer(issue("A-1"), link=link), answer(issue("A-2"))]))
    report = scan(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert ids(report) == ["A-1"]
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "link",
    [
        "https://{host}{rest}?offset=1",
        "http://{other}{rest}?offset=1",
        "//{other}{rest}?offset=1",
        "http://user@{host}{rest}?offset=1",
        "http://{host}{plain}?offset=1",
        "http://{host}@{other}{rest}?offset=1",
        "/rest/orgs/other/packages/x/issues?offset=1",
        "{another}?offset=1",
        "{rest}/../../../../../steal?offset=1",
        "{rest}?version=2026-09-09&limit=1000",
        "{rest}",
        "http://[{rest}",
        "javascript:alert(1)",
        "\\\\{other}{rest}?offset=1",
    ],
)
def test_a_link_to_another_place_is_never_followed(link: str, serve: Serve, scan: SnykScan) -> None:
    elsewhere, snyk = serve(reply(b"{}")), Snyk()
    server = serve(snyk)
    forms = {"host": urlsplit(server.base_uri).netloc, "other": urlsplit(elsewhere.base_uri).netloc}
    forms |= {"rest": issues_path(), "plain": issues_path(root=""), "another": issues_path("other")}
    snyk.pages = {"lib": [answer(issue("A-1"), link=link.format(**forms)), answer(issue("A-2"))]}
    report = scan(server)
    assert report["scan"]["message"] == f"{DONE}, but some package issue pages were truncated. {UNFOLLOWED}"
    assert report["scan"]["status"] == "PARTIAL"
    assert ids(report) == ["A-1"]
    assert row(report)["assessment"]["queryComplete"] is False
    assert len(server.requests) == 1
    assert elsewhere.requests == []


# ported: SnykVulnerabilityProviderTests.explainsEnterprisePlanOn403RefusesCrossOriginNextLinksAndMasksToken
def test_a_link_to_another_host_with_nothing_found_is_an_error(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[answer(link="https://attacker.example/steal")])))
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{NAME} scan failed: {UNFOLLOWED}"


@pytest.mark.parametrize(
    "links",
    [
        {"next": {"url": "/rest/orgs/x/issues?offset=1"}},
        {"next": 5},
        {"next": ["/rest/orgs/x/issues?offset=1"]},
        ["/rest/orgs/x/issues?offset=1"],
        {"next": ""},
        {"next": {"href": ""}},
        5,
    ],
    ids=[
        "object without href",
        "number",
        "list in next",
        "links as list",
        "blank string",
        "blank href",
        "links number",
    ],
)
def test_an_unusable_next_link_is_never_clean(links: object, serve: Serve, scan: SnykScan) -> None:
    empty = scan(serve(Snyk(lib=[{**answer(), "links": links}])))
    assert empty["scan"]["status"] == "ERROR"
    assert empty["scan"]["message"] == f"{NAME} scan failed: {UNFOLLOWED}"
    assert row(empty)["assessment"]["queryComplete"] is False
    partial = scan(serve(Snyk(lib=[{**answer(issue("A-1")), "links": links}])))
    assert partial["scan"]["status"] == "PARTIAL"
    assert partial["scan"]["message"] == f"{DONE}, but some package issue pages were truncated. {UNFOLLOWED}"
    assert ids(partial) == ["A-1"]
    assert row(partial)["assessment"]["queryComplete"] is False


@pytest.mark.parametrize(
    "links", [None, {}, {"next": None}, "omit"], ids=["null links", "empty", "null next", "absent"]
)
def test_a_missing_or_null_next_link_means_no_next_page(links: object, serve: Serve, scan: SnykScan) -> None:
    body = answer()
    if links == "omit":
        body.pop("links")
    else:
        body["links"] = links
    report = scan(serve(Snyk(lib=[body])))
    assert report["scan"]["status"] == "SCANNED"
    assert row(report)["assessment"]["queryComplete"] is True


def test_pages_without_end_stop_at_ten(serve: Serve, scan: SnykScan) -> None:
    pages = [answer(issue(f"A-{n}"), link=f"{issues_path()}?offset={n + 1}") for n in range(12)]
    server = serve(Snyk(lib=pages))
    report = scan(server)
    assert len(server.requests) == 10
    assert report["scan"]["message"] == f"{CUT} returned more than 10 pages."
    assert report["scan"]["status"] == "PARTIAL"
    assert len(ids(report)) == 10


def test_an_issue_on_two_pages_is_listed_once_and_the_first_page_first(serve: Serve, scan: SnykScan) -> None:
    pages = [answer(issue("B-1"), link=f"{issues_path()}?offset=1"), answer(issue("B-1"), issue("A-1"))]
    server = serve(Snyk(lib=pages))
    assert sorted(ids(scan(server))) == ["A-1", "B-1"]
    assert ids(scan(server, limits={"MAX_ADVISORIES": "1"})) == ["B-1"]


def test_links_in_a_circle_end(serve: Serve, scan: SnykScan) -> None:
    pages = [answer(issue(f"A-{n}"), link=f"{issues_path()}?offset={1 + n % 2}") for n in range(3)]
    server = serve(Snyk(lib=pages))
    assert scan(server)["scan"]["status"] == "PARTIAL"
    assert len(server.requests) == 3


def test_a_later_page_that_fails_keeps_the_findings(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[answer(issue("A-1"), link=f"{issues_path()}?offset=1")])))
    assert ids(report) == ["A-1"]
    assert report["scan"]["message"] == f"{CUT} returned HTTP 404."
    assert row(report)["assessment"]["queryComplete"] is False


def test_an_unreadable_issue_on_an_earlier_page_keeps_the_package_incomplete(serve: Serve, scan: SnykScan) -> None:
    pages = [
        answer(issue("A-1"), {"attributes": {"title": "No id"}}, link=f"{issues_path()}?offset=1"),
        answer(issue("A-2")),
    ]
    report = scan(serve(Snyk(lib=pages)))
    assert ids(report) == ["A-1", "A-2"]
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but some issues could not be read or are about another package."
    assert row(report)["assessment"]["queryComplete"] is False


def test_a_confirmed_earlier_page_keeps_the_package_known_when_a_later_page_is_empty(
    serve: Serve, scan: SnykScan
) -> None:
    pages = [answer(link=f"{issues_path()}?offset=1"), {**answer(), "meta": {}}]
    report = scan(serve(Snyk(lib=pages)))
    assert report["scan"]["status"] == "SCANNED"
    assert row(report)["assessment"]["queryComplete"] is True


def test_a_later_page_stopped_after_another_workers_refusal_is_truncated(
    serve: Serve, scan: SnykScan, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = threading.Event()

    class TrackedEvent(threading.Event):
        def set(self) -> None:
            super().set()
            recorded.set()

    monkeypatch.setattr(snyk_module, "Event", TrackedEvent)
    page_one = json.dumps(answer(issue("A-1"), link=f"{issues_path()}?offset=1")).encode()

    def handler(request: BaseHTTPRequestHandler) -> None:
        if "other" in request.path:
            reply(b"{}", 429)(request)
            return
        recorded.wait(5)
        reply(page_one, 200)(request)

    server = serve(handler)
    report = scan(server, LIB, OTHER)
    assert ids(report) == ["A-1"]
    assert report["scan"]["status"] == "PARTIAL"
    assert "some package issue pages were truncated" in report["scan"]["message"]
    assert f"{QUERY} was stopped after a refusal." in report["scan"]["message"]
    assert row(report)["assessment"]["queryComplete"] is False
    assert all("offset=1" not in path for _method, path, _headers, _body in server.requests)


# --- matching --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "named",
    [
        package("other"),
        package("lib", "1.0.1"),
        package(kind="npm"),
        {"url": "no package URL", "name": "lib", "version": "1.0.0"},
        {"name": "lib", "version": "1.0.1", "type": "pypi"},
        {"name": "lib", "version": "1.0.0", "type": "npm"},
        {"name": "lib"},
    ],
    ids=str,
)
def test_an_answer_about_another_package_makes_only_its_own_unknown(
    named: dict[str, Any], serve: Serve, scan: SnykScan
) -> None:
    wrong = {**answer(issue("A-1")), "meta": {"package": named}}
    report = scan(serve(Snyk(lib=[wrong], other=[answer(issue("B-1"), name="other", version="2.0")])), LIB, OTHER)
    assert report["scan"]["message"] == (
        f"{DONE}, but 1 package query was not completed. {QUERY} did not return the issues of the requested package."
    )
    assert report["scan"]["status"] == "PARTIAL"
    assert ids(report) == []
    assert row(report)["assessment"]["queryComplete"] is False
    assert ids(report, "other") == ["B-1"]
    assert row(report, "other")["assessment"]["detailAssessmentComplete"] is True


@pytest.mark.parametrize("meta", [None, {}, {"package": {}}, {"package": None}, "text"], ids=str)
def test_an_empty_answer_that_names_no_package_is_not_clean(meta: object, serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[{**answer(), "meta": meta}])))
    assert report["scan"]["message"] == f"{DONE}, but some packages were not confirmed by Snyk."
    assert report["scan"]["status"] == "PARTIAL"
    assert row(report)["assessment"]["queryComplete"] is False


def test_a_package_that_snyk_did_not_find_is_not_clean(serve: Serve, scan: SnykScan) -> None:
    meta = {"package": package(), "match": {"details": {"name_version": False, "checksum": None}}}
    report = scan(serve(Snyk(lib=[{**answer(), "meta": meta}])))
    assert report["scan"]["message"] == f"{DONE}, but some packages were not confirmed by Snyk."


@pytest.mark.parametrize("named", [package(), {"name": "LIB", "version": "1.0", "type": "pypi"}, None], ids=str)
def test_issues_about_the_package_confirm_it(named: Any, serve: Serve, scan: SnykScan) -> None:
    listed = issue("A-1", coordinates=coordinates("2.0", *([] if named is None else [named])))
    report = scan(serve(Snyk(lib=[{**answer(listed), "meta": {}}])))
    assert report["scan"]["status"] == "SCANNED"
    assert only(report).get("fixedVersions") == ["2.0"]


@pytest.mark.parametrize(
    "unreadable",
    [{"attributes": {"title": "No id"}}, "text", None, issue("X-1", coordinates=coordinates("9.0", package("other")))],
    ids=["no id", "text", "null", "another package"],
)
def test_an_issue_that_cannot_be_used_is_not_dropped_silently(unreadable: object, serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[answer(issue("A-1"), unreadable)])))
    assert ids(report) == ["A-1"]
    assert report["scan"]["message"] == f"{DONE}, but some issues could not be read or are about another package."
    assert row(report)["assessment"]["queryComplete"] is False


@pytest.mark.parametrize("body", [{}, {"data": None}, {"data": {"id": "A-1"}}, {"errors": []}], ids=str)
def test_an_answer_without_a_list_is_an_error(body: object, serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[body])))
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == (
        f"{NAME} scan failed: {QUERY} did not return the issues of the requested package."
    )


def test_an_answer_with_errors_beside_empty_data_is_not_clean(serve: Serve, scan: SnykScan) -> None:
    broken = {**answer(), "errors": [{"status": "500", "detail": "backend failure"}]}
    failed = scan(serve(Snyk(lib=[broken])))
    assert failed["scan"]["status"] == "ERROR"
    assert failed["scan"]["message"] == (
        f"{NAME} scan failed: {QUERY} did not return the issues of the requested package."
    )
    assert row(failed)["assessment"]["queryComplete"] is False
    clean = scan(serve(Snyk(lib=[{**answer(), "errors": []}])))
    assert clean["scan"]["status"] == "SCANNED"
    assert row(clean)["assessment"]["queryComplete"] is True


# --- one issue -------------------------------------------------------------------------------------------------------

TOP_CVSS3 = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"  # 9.8


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"severities": [{"vector": CVSS4}, {"type": "primary", "vector": TOP_CVSS3}]}, ("CRITICAL", 9.3, "4.0")),
        ({"severities": [{"vector": TOP_CVSS3}, {"type": "Primary", "vector": CVSS3}]}, ("HIGH", 7.5, "3.1")),
        ({"severities": [{"vector": CVSS3}, {"vector": TOP_CVSS3}]}, ("CRITICAL", 9.8, "3.1")),
        ({"severities": [{"score": 9.9}, {"type": "primary", "score": 5.0}]}, ("MEDIUM", 5.0, None)),
        ({"severities": [{"score": 11}, {"score": 3.1, "vector": "AV:N"}]}, ("LOW", 3.1, None)),
        ({"severities": [{"vector": CVSS3}], "effective_severity_level": "Critical"}, ("CRITICAL", 7.5, "3.1")),
        ({"severities": [{"vector": CVSS3}], "effective_severity_level": "new"}, ("HIGH", 7.5, "3.1")),
        ({"effective_severity_level": "moderate"}, ("MEDIUM", None, None)),
        ({"effective_severity_level": "info"}, ("NONE", None, None)),
        ({}, ("UNKNOWN", None, None)),
        ({"severities": {"score": 5.0}}, ("UNKNOWN", None, None)),
    ],
)
def test_severity_and_score(
    attributes: dict[str, Any], expected: tuple[object, ...], serve: Serve, scan: SnykScan
) -> None:
    found = only(scan(serve(Snyk(lib=[answer(issue(**attributes))]))))
    shown = (found.get("severity"), found.get("score"), found.get("cvssVersion"))
    assert shown == expected


@pytest.mark.parametrize(
    ("installed", "upgrade", "expected"),
    [
        ("1.9", "1.10, 2.0,", ["1.10", "2.0"]),
        ("1.10", "1.9,2.0", ["2.0"]),
        ("1.0", "1.0.0", []),
        ("1.0", "latest", []),
        ("1.0", None, []),
        ("1.0", 7, []),
    ],
)
def test_only_a_newer_version_is_a_fix(
    installed: str, upgrade: object, expected: list[str], serve: Serve, scan: SnykScan
) -> None:
    listed = issue(coordinates=coordinates(upgrade, package("lib", installed)))
    report = scan(serve(Snyk(lib=[answer(listed, version=installed)])), Package("lib", installed, None))
    assert only(report).get("fixedVersions") == expected
    assert only(report).get("fixAvailable") is bool(expected)


def test_a_remedy_for_another_package_is_no_fix(serve: Serve, scan: SnykScan) -> None:
    listed = issue(coordinates=[*coordinates("9.0", package("other")), *coordinates("2.0", package())])
    assert only(scan(serve(Snyk(lib=[answer(listed)])))).get("fixedVersions") == ["2.0"]


def test_aliases_leave_out_the_issue_itself_and_weaknesses(serve: Serve, scan: SnykScan) -> None:
    problems = [{"id": "snyk-python-lib-1"}, {"id": "cwe-79"}, {"id": "79", "source": "CWE"}, {"id": "CVE-2026-0001"}]
    assert only(scan(serve(Snyk(lib=[answer(issue(problems=[*problems, "text"]))])))).get("aliases") == [
        "CVE-2026-0001"
    ]


def test_references_are_twenty_distinct_web_addresses(serve: Serve, scan: SnykScan) -> None:
    links = [{"url": "javascript:alert(1)"}, {"url": "https://e.org/0"}, "text", None]
    links += [{"url": f"https://e.org/{n}"} for n in range(30)]
    shown = only(scan(serve(Snyk(lib=[answer(issue(slots={"references": links}))])))).get("references", [])
    assert shown[:2] == ["https://security.snyk.io/vuln/SNYK-PYTHON-LIB-1", "https://e.org/0"]
    assert len(shown) == 20


def test_the_advisory_limit_is_shared_by_the_packages(serve: Serve, scan: SnykScan) -> None:
    pages = {"lib": [answer(issue("A-1"), issue("A-2"))], "other": [answer(issue("B-1"), name="other", version="2.0")]}
    exact = scan(serve(Snyk(**pages)), LIB, OTHER, limits={"MAX_ADVISORIES": "3"})
    capped = scan(serve(Snyk(**pages)), LIB, OTHER, limits={"MAX_ADVISORIES": "2"})
    assert exact["scan"]["status"] == "SCANNED"
    assert capped["scan"]["message"] == f"{DONE}, but configured package or advisory limits were applied."
    assert (ids(capped), ids(capped, "other")) == (["A-1", "A-2"], [])
    assert row(capped, "other")["assessment"]["detailAssessmentComplete"] is False


def test_the_package_limit_is_partial(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[answer()])), LIB, OTHER, limits={"MAX_PACKAGES": "1"})
    assert report["scan"]["message"] == f"{DONE}, but configured package or advisory limits were applied."
    assert row(report, "other")["assessment"]["queryComplete"] is False


# --- failures --------------------------------------------------------------------------------------------------------

MANY = tuple(Package(f"package-{n}", "1", None) for n in range(40))
REFUSALS = {
    401: f"authentication failed; check {PREFIX}TOKEN, and that {PREFIX}BASE_URI is the address of the region of the "
    "Snyk account, such as https://api.eu.snyk.io/rest",
    403: "access denied; Snyk limits this API to Enterprise plans, and the token needs read access to the organization",
    429: "rate limit exceeded; Snyk documents 180 requests per minute for this API",
}


# ported: SnykVulnerabilityProviderTests.explainsEnterprisePlanOn403RefusesCrossOriginNextLinksAndMasksToken
@pytest.mark.parametrize("status", REFUSALS)
def test_the_first_refusal_stops_the_scan(status: int, serve: Serve, scan: SnykScan) -> None:
    canary = f"detail-{secrets.token_hex(8)}"
    server = serve(reply(json.dumps({"errors": [{"status": str(status), "detail": canary}]}).encode(), status))
    report = scan(server, *MANY)
    assert report["scan"]["message"] == f"{NAME} scan failed: {QUERY} returned HTTP {status} ({REFUSALS[status]})."
    assert report["scan"]["status"] == "ERROR"
    assert len(server.requests) <= 8  # the ones that were already under way
    assert canary not in json.dumps(report)


@pytest.mark.parametrize("status", REFUSALS)
def test_the_single_flight_lock_is_released_after_a_refusal(status: int, serve: Serve, scan: SnykScan) -> None:
    def respond(handler: BaseHTTPRequestHandler) -> None:
        if len(server.requests) == 1:
            reply(b"{}", status)(handler)
            return
        reply(json.dumps(answer()).encode(), 200)(handler)

    server = serve(respond)
    service = scan.service(LIB, BASE_URI=server.base_uri)
    failed = service.scan()
    assert failed["scan"]["status"] == "ERROR"
    recovered = service.scan()
    assert recovered["scan"]["status"] == "SCANNED"
    assert row(recovered)["assessment"]["queryComplete"] is True


def test_a_refusal_after_some_answers_is_partial(serve: Serve, scan: SnykScan) -> None:
    def limited(handler: BaseHTTPRequestHandler) -> None:
        name = unquote(handler.path).partition("pkg:pypi/")[2].partition("@")[0]
        reply(json.dumps(answer(name=name, version="1")).encode(), 200 if len(server.requests) <= 20 else 429)(handler)

    server = serve(limited)
    report = scan(server, *MANY)
    done = report["scan"]["packagesScanned"]
    assert 13 <= done <= 20
    assert len(server.requests) <= 28
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"{DONE}, but {40 - done} package queries were not completed. {QUERY} returned HTTP 429 ({REFUSALS[429]})."
    )


def test_a_failed_package_leaves_the_others(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk(lib=[answer(issue("A-1"))])), LIB, OTHER)
    assert report["scan"]["message"] == f"{DONE}, but 1 package query was not completed. {QUERY} returned HTTP 404."
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["packagesScanned"] == 1
    assert ids(report) == ["A-1"]
    assert row(report, "other")["assessment"]["queryComplete"] is False


def test_all_packages_failed_is_an_error(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(Snyk()), LIB, OTHER)
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{NAME} scan failed: {QUERY} returned HTTP 404."


def test_packages_are_asked_for_at_the_same_time(serve: Serve, scan: SnykScan) -> None:
    both = threading.Barrier(2, timeout=5)  # breaks unless two requests wait at once
    snyk = Snyk(lib=[answer(issue("A-1"))], other=[answer(issue("B-1"), name="other", version="2.0")])

    def together(handler: BaseHTTPRequestHandler) -> None:
        both.wait()
        snyk(handler)

    report = scan(serve(together), LIB, OTHER)
    assert report["scan"]["message"] == f"{DONE}."
    assert (ids(report), ids(report, "other")) == (["A-1"], ["B-1"])


def test_the_deadline_keeps_the_answers_before_it(serve: Serve, scan: SnykScan) -> None:
    over = threading.Event()
    snyk = Snyk(lib=[answer(issue("A-1"))])

    def slow(handler: BaseHTTPRequestHandler) -> None:
        if "other" in handler.path:
            over.wait(30)
        snyk(handler)

    try:
        report = scan(serve(slow), LIB, OTHER, limits={"SCAN_TIMEOUT": "2s"})
        nothing = scan(serve(slow), OTHER, limits={"SCAN_TIMEOUT": "1s"})
    finally:
        over.set()
    assert report["scan"]["status"] == "PARTIAL"
    assert "but the scan deadline was reached; 1 package query was not completed." in report["scan"]["message"]
    assert ids(report) == ["A-1"]
    assert row(report, "other")["assessment"]["queryComplete"] is False
    assert nothing["scan"]["status"] == "ERROR"
    assert "deadline" in nothing["scan"]["message"]


def test_an_answer_above_two_mebibytes_is_an_error_that_says_so(serve: Serve, scan: SnykScan) -> None:
    report = scan(serve(reply(b'{"a": "' + b"x" * (2 * 1024 * 1024) + b'"}')))
    assert report["scan"]["message"] == f"{NAME} scan failed: {QUERY} returned more than 2097152 bytes."


def test_a_long_answer_is_read_in_linear_time() -> None:
    from sharpit.engine.collectors.vulns.snyk_wire import next_query, read_page

    def seconds(count: int) -> float:
        problems = [{"id": f"A-{n}"} for n in range(count)]
        listed = issue(problems=problems, coordinates=coordinates("2.0," * count, package()))
        path = issues_path(root="")
        best = 60.0
        for _ in range(5):
            started = time.perf_counter()
            read_page(answer(listed), LIB)
            next_query(f"{path}?{'a=b&' * count}", "https://api.snyk.io/rest", path)
            best = min(best, time.perf_counter() - started)
        return best

    assert seconds(16_000) < 10 * seconds(4_000)  # four times the size; quadratic is sixteen


# --- the token -------------------------------------------------------------------------------------------------------


def test_no_form_of_the_token_reaches_the_report(serve: Serve, scan: SnykScan) -> None:
    token = "~~~???/" + secrets.token_hex(8)
    forms = [token, f"token {token}", quote(token), quote(token, safe="")]
    text = " | ".join([*forms, *map(str.upper, forms)])
    links = [{"url": f"https://e.org/{quote(form, safe='')}"} for form in forms]
    listed = issue(
        f"INT-{token}",
        title=text,
        description=f"{text} {ORG}",
        problems=[{"id": form} for form in forms],
        slots={"references": links},
    )
    report = scan(serve(Snyk(lib=[answer(listed)])), TOKEN=token)
    shown = json.dumps(report)
    assert report["scan"]["status"] == "SCANNED"
    assert [form for form in forms if form.lower() in shown.lower()] == []
    assert ORG in only(report)["details"]  # not a secret, and shown as sent


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("case", ["refused", "echoed", "in the base URI"])
def test_no_surface_shows_a_planted_token(
    case: str, exposure: str, serve: Serve, check_surfaces: CheckSurfaces
) -> None:
    token, password = (prefix + secrets.token_hex(20) for prefix in ("snyk", "pw"))
    texts = {"description": token, "problems": [{"id": f"ALIAS-{token}", "url": f"https://e.org/?k={token}"}]}
    echoing = Snyk(lib=[answer(issue(f"INT-{token}", **texts))])
    server = serve(reply(f"denied {token}".encode(), 401) if case == "refused" else echoing)
    base_uri = f"https://x:{password}@snyk.internal" if case == "in the base URI" else server.base_uri
    environ = {PREFIX + "BASE_URI": base_uri, PREFIX + "TOKEN": token, PREFIX + "ORG_ID": ORG}
    environ["SHARPIT_VULNERABILITIES_PROVIDER"] = "snyk"
    status = {"refused": "ERROR", "echoed": "SCANNED", "in the base URI": "DISABLED"}[case]
    environment = {"token", "password"} if case == "in the base URI" else {"token"}
    check_surfaces(environ, exposure, {"token": token, "password": password}, environment, status)
