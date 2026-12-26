"""Sonatype Nexus IQ, components and advisory details (BootUI ``NexusIqVulnerabilityProviderTests``).

Every case starts from ``SHARPIT_*`` values and ends at the rendered report, against a loopback server. The answers
follow Sonatype's documentation of the component details and vulnerability details APIs; none was recorded from a real
server.
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import pytest
from loopback import Serve, reply, serving
from nexusiq import CVSS3, CVSS4, FAILED, NAME, PREFIX, NexusIq, Scan, component, detail, ids, issue, only, row

from conftest import SideEffectGuard
from sharpit.engine.collectors.vulns.epss import EpssClient, EpssResult
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider_support import coordinate
from sharpit.settings import load_settings

LIB = Package("lib", "1.0.0", None)
DONE = f"Scan completed against {NAME}"
UNORDERED = f"{NAME} did not return the requested components in their order."


@pytest.fixture
def serve() -> Iterator[Serve]:
    with serving() as start:
        yield start


@pytest.fixture
def scan(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Scan:
    return Scan(tmp_state_dir, monkeypatch)


# --- settings --------------------------------------------------------------------------------------------------------

LOGIN = {"BASE_URI": "https://iq.internal", "USERNAME": "canary-user", "TOKEN": "canary-token"}
RULE = "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
INVALID_URI = f"is disabled because {PREFIX}BASE_URI is invalid. {RULE}"
REQUIRES_LOGIN = f"requires {PREFIX}USERNAME and {PREFIX}TOKEN."
UNSENDABLE = "contains a control character or invalid text."
COLON = f"is disabled because {PREFIX}USERNAME contains a colon, which ends the user name of a Basic login."


# ported: NexusIqVulnerabilityProviderTests.validatesRequiredSettingsMasksSecretsAndHandlesAuthFailuresSafely
@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"BASE_URI": "", "USERNAME": "", "TOKEN": ""}, f"requires {PREFIX}BASE_URI."),
        ({"BASE_URI": ""}, f"requires {PREFIX}BASE_URI."),
        ({"BASE_URI": "https://canary:pw@iq.internal"}, INVALID_URI),
        ({"BASE_URI": "http://iq.internal", "TOKEN": ""}, INVALID_URI),
        ({"USERNAME": ""}, REQUIRES_LOGIN),
        ({"TOKEN": ""}, REQUIRES_LOGIN),
        ({"TOKEN": "canary"}, REQUIRES_LOGIN),
        ({"USERNAME": "canary:user"}, COLON),
        ({"USERNAME": "canary\nuser"}, f"is disabled because {PREFIX}USERNAME {UNSENDABLE}"),
        ({"TOKEN": "canary\x85token"}, f"is disabled because {PREFIX}TOKEN {UNSENDABLE}"),
        ({"TOKEN": "canary\udc85token"}, f"is disabled because {PREFIX}TOKEN {UNSENDABLE}"),
    ],
)
def test_a_setting_that_is_missing_or_invalid_is_named(
    changed: dict[str, str], reason: str, scan: Scan, no_side_effects: SideEffectGuard
) -> None:
    service = scan.service(**{**LOGIN, **changed})
    unscanned, refused = service.report(), service.scan()
    assert unscanned["scanningEnabled"] is False
    assert unscanned["scan"]["message"] == f"{NAME} scanning {reason}"
    assert refused["scan"]["message"] == f"{NAME} scanning {reason}"
    assert refused["scan"]["status"] == "DISABLED"
    assert no_side_effects.violations == []


def test_the_credentials_are_in_no_repr_and_no_warning() -> None:
    user, token = (secrets.token_hex(12) for _ in range(2))
    values = {"BASE_URI": f"ftp://{token}@iq.internal", "USERNAME": user, "TOKEN": token}
    settings = load_settings({}, {PREFIX + name: value for name, value in values.items()})
    assert settings.warnings == (f"Ignoring invalid {PREFIX}BASE_URI value",)
    assert settings.vulnerabilities_nexus_iq_username == user
    assert settings.vulnerabilities_nexus_iq_token == token
    assert user not in repr(settings)
    assert token not in repr(settings)


def test_a_token_below_eight_characters_is_invalid() -> None:
    settings = load_settings({}, {f"{PREFIX}TOKEN": "short-1"})
    assert settings.warnings == (f"Ignoring invalid {PREFIX}TOKEN value",)
    assert settings.vulnerabilities_nexus_iq_token is None


def test_a_report_sends_no_request(serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq())
    report = scan.service(BASE_URI=server.base_uri).report()
    assert report["scanningEnabled"] is True
    assert report["scan"]["scanner"] == NAME
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert server.requests == []


# --- reading a server ------------------------------------------------------------------------------------------------

JINJA_CVE = detail(
    "CVE-2017-5929",
    vulnIds=["CVE-2017-5929", "sonatype-2017-0102"],
    vulnerabilityLink="https://nvd.nist.gov/vuln/detail/CVE-2017-5929",
    mainSeverity={"source": "cve_cvss_3", "score": 9.8, "vector": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
    description="Jinja before 2.11.3 sandbox vulnerability.",
    explanationMarkdown="The sandbox evaluates untrusted data.",
    recommendationMarkdown="Upgrade jinja2 to 2.11.3 or newer.",
    advisories=[{"referenceType": "PROJECT", "url": "https://example.org/advisory"}],
)
JINJA_SONATYPE = detail(
    "sonatype-2017-0102",
    vulnIds=["CVE-2017-5929", "sonatype-2017-0102"],
    mainSeverity={"source": "sonatype_cvss_4", "score": 9.3, "vector": CVSS4},
    description="Sonatype deep-dive advisory.",
)


# ported: NexusIqVulnerabilityProviderTests.scansSonatypeComponentAndVulnerabilityDetailsWithCloudPrefixAndOptionalRemediation  # noqa: E501
def test_scans_component_and_vulnerability_details_with_the_cloud_prefix(serve: Serve, scan: Scan) -> None:
    issues = [
        issue("CVE-2017-5929", severity=9.8, url="https://nvd.nist.gov/vuln/detail/CVE-2017-5929"),
        issue("sonatype-2017-0102", severity=8.1, url="https://iq.internal/vuln/sonatype-2017-0102"),
    ]
    listed = [component("jinja2", "2.10", *issues), component("markupsafe", "2.0.1")]
    server = serve(NexusIq(listed, [JINJA_CVE, JINJA_SONATYPE], prefix="/platform"))
    packages = (Package("jinja2", "2.10", None), Package("markupsafe", "2.0.1", None))
    report = scan(
        server, *packages, BASE_URI=server.base_uri + "/platform/", USERNAME="iq-user", TOKEN="iq-secret-token"
    )
    assert report["scan"]["status"] == "SCANNED"
    method, path, headers, body = server.requests[0]
    assert (method, path) == ("POST", "/platform/api/v2/components/details")
    assert json.loads(body) == {
        "components": [{"packageUrl": "pkg:pypi/jinja2@2.10"}, {"packageUrl": "pkg:pypi/markupsafe@2.0.1"}]
    }
    assert headers["authorization"] == "Basic " + base64.b64encode(b"iq-user:iq-secret-token").decode()
    assert report["scan"]["scanner"] == NAME
    assert report["scan"]["message"] == f"{DONE}."
    assert report["scan"]["packagesScanned"] == 2
    assert report["vulnerable"] == 1
    assert report["scan"]["vulnerabilitiesFound"] == 1  # the two advisories share their identifiers
    affected = row(report, "jinja2")
    assert affected["highestSeverity"] == "CRITICAL"
    assert affected["assessment"]["queryComplete"] is True
    assert affected["assessment"]["detailAssessmentComplete"] is True
    found = {entry["id"]: entry for entry in affected["vulnerabilities"]}
    assert set(found) == {"CVE-2017-5929", "sonatype-2017-0102"}
    cve, sonatype = found["CVE-2017-5929"], found["sonatype-2017-0102"]
    assert (cve["cvssVersion"], cve["score"]) == ("3.1", 9.8)
    assert cve["summary"] == "Jinja before 2.11.3 sandbox vulnerability."
    assert cve["details"] == (
        "The sandbox evaluates untrusted data.\n\nRecommendation:\nUpgrade jinja2 to 2.11.3 or newer."
    )
    assert cve["references"] == ["https://nvd.nist.gov/vuln/detail/CVE-2017-5929", "https://example.org/advisory"]
    assert (sonatype["cvssVersion"], sonatype["score"]) == ("4.0", 9.3)
    assert sonatype["aliases"] == ["CVE-2017-5929"]
    assert row(report, "markupsafe")["assessment"]["detailAssessmentComplete"] is True


# ported: NexusIqVulnerabilityProviderTests.marksUnknownMatchStateAndFailedDetailLookupAsPartialWithoutClaimingClean
def test_an_unknown_component_and_a_failed_detail_are_partial(serve: Serve, scan: Scan) -> None:
    known = issue("sonatype-2026-9999", severity=7.4, url="https://iq.internal/vuln/sonatype-2026-9999")
    unknown = {"matchState": "unknown", "securityData": {"securityIssues": []}}
    server = serve(NexusIq([unknown, component("known-vuln", "1.0.0", known)]))
    report = scan(server, Package("unindexed-lib", "1.0.0", None), Package("known-vuln", "1.0.0", None))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"{DONE}, but 1 advisory detail fetch failed; some components were unrecognized by Nexus IQ. "
        f"{NAME} advisory detail lookup returned HTTP 404."
    )
    unindexed = row(report, "unindexed-lib")
    assert unindexed["assessment"]["queryComplete"] is True
    assert unindexed["assessment"]["detailAssessmentComplete"] is False
    scored = row(report, "known-vuln")
    assert scored["highestSeverity"] == "HIGH"
    assert scored["assessment"]["detailAssessmentComplete"] is False
    found = scored["vulnerabilities"][0]
    assert (found["score"], found["cvssVersion"]) == (7.4, None)
    assert found["summary"] == "sonatype-2026-9999"


@pytest.mark.parametrize(
    ("version", "sent"),
    [
        ("2.1.0+cu121", "pkg:pypi/torch@2.1.0%2Bcu121"),
        ("1!2.0", "pkg:pypi/torch@1%212.0"),
        ("2.0?type=x#y", "pkg:pypi/torch@2.0%3Ftype%3Dx%23y"),
    ],
)
def test_a_version_is_encoded_once(version: str, sent: str, serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq([component("torch", quote(version, safe=""))]))
    report = scan(server, Package("torch", version, None))
    assert report["scan"]["status"] == "SCANNED"
    assert json.loads(server.requests[0][3]) == {"components": [{"packageUrl": sent}]}


def test_a_token_outside_ascii_is_sent_as_utf_8(serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq([component()]))
    report = scan(server, USERNAME="jörg", TOKEN="pässwörter-€")
    assert report["scan"]["status"] == "SCANNED"
    sent = server.requests[0][2]["authorization"].removeprefix("Basic ")
    assert base64.b64decode(sent).decode("utf-8") == "jörg:pässwörter-€"


# --- matching --------------------------------------------------------------------------------------------------------

PYPI = {"format": "pypi", "coordinates": {"name": "Zope.Interface", "version": "7.2.0", "extension": "whl"}}


@pytest.mark.parametrize(
    "named",
    [
        {"packageUrl": "pkg:pypi/zope.interface@7.2?extension=whl&qualifier=py3-none-any"},
        {"packageUrl": "PKG:PyPI/Zope_Interface@7.2.0"},
        {"packageUrl": None, "componentIdentifier": PYPI},
        {"componentIdentifier": PYPI},
    ],
    ids=str,
)
def test_an_entry_names_the_requested_package(named: dict[str, Any], serve: Serve, scan: Scan) -> None:
    listed = [{**component("x", "1", issue()), "component": named}]
    report = scan(serve(NexusIq(listed, [detail()])), Package("zope-interface", "7.2", None))
    assert report["scan"]["status"] == "SCANNED"
    assert ids(report, "zope-interface") == ["CVE-2026-0001"]


@pytest.mark.parametrize(
    "entry",
    [
        component("other", "1.0.0"),
        component("lib", "1.0.1"),
        {**component(), "component": {"packageUrl": "pkg:npm/lib@1.0.0"}},
        {**component(), "component": {"packageUrl": "pkg:pypi/lib"}},
        {**component(), "component": {"packageUrl": "no package URL", "componentIdentifier": PYPI}},
        {**component(), "component": {"componentIdentifier": {**PYPI, "format": "npm"}}},
        {**component(), "component": {"componentIdentifier": {"format": "pypi", "coordinates": {"name": "lib"}}}},
        {**component(), "component": {}},
        {**component("lib", "1.0.0", issue()), "component": None, "matchState": "unknown"},
        {**component("other", "1.0.0"), "matchState": "unknown"},
        {},
        None,
        "text",
    ],
    ids=str,
)
def test_an_entry_for_another_package_is_no_answer(entry: object, serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq([entry], [detail()])))
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{NAME} scan failed: {UNORDERED}"
    assert row(report)["assessment"]["queryComplete"] is False
    assert ids(report) == []


OTHER = Package("other", "2.0", None)


@pytest.mark.parametrize(
    ("listed", "cause"),
    [
        ([component("other", "2.0"), component()], UNORDERED),
        ([component()], f"{NAME} returned 1 componentDetails entries for 2 requested components."),
        (
            [component(), component("other", "2.0"), component("other", "2.0")],
            f"{NAME} returned 3 componentDetails entries for 2 requested components.",
        ),
        (None, f"{NAME} response did not contain a componentDetails array."),
        ({"0": component()}, f"{NAME} response did not contain a componentDetails array."),
    ],
    ids=["reordered", "shorter", "longer", "missing", "no list"],
)
def test_a_list_that_does_not_fit_the_request_is_an_error(listed: Any, cause: str, serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq(listed)), LIB, OTHER)
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{NAME} scan failed: {cause}"
    assert report["scan"]["packagesScanned"] == 0


THREE = tuple(Package(name, "1", None) for name in ("a", "b", "c"))


def test_one_entry_for_another_package_leaves_the_others(serve: Serve, scan: Scan) -> None:
    listed = [component("a", "1", issue("A-1")), component("other", "1", issue("X-1")), component("c", "1")]
    report = scan(serve(NexusIq(listed, [detail("A-1"), detail("X-1")])), *THREE)
    assert report["scan"]["message"] == f"{DONE}, but 1 component query was not completed. {UNORDERED}"
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["packagesScanned"] == 2
    assert ids(report, "a") == ["A-1"]
    assert ids(report, "b") == []
    assert row(report, "b")["assessment"]["queryComplete"] is False
    assert row(report, "c")["assessment"]["detailAssessmentComplete"] is True


@pytest.mark.parametrize("order", ["acb", "bac", "bca", "cab", "cba"])
def test_a_reordered_answer_gives_no_package_the_findings_of_another(order: str, serve: Serve, scan: Scan) -> None:
    listed = [component(name, "1", issue(f"{name}-1")) for name in order]
    report = scan(serve(NexusIq(listed, [detail(f"{name}-1") for name in order])), *THREE)
    kept = {name for name, asked in zip(order, "abc", strict=True) if name == asked}
    assert {name: ids(report, name) for name in "abc"} == {
        name: [f"{name}-1"] if name in kept else [] for name in "abc"
    }
    assert {name for name in "abc" if row(report, name)["assessment"]["queryComplete"]} == kept
    assert report["scan"]["status"] == ("PARTIAL" if kept else "ERROR")


@pytest.mark.parametrize("state", ["unknown", "UNKNOWN", None, "", "new-state", 1])
def test_only_a_known_match_state_can_be_clean(state: object, serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq([{**component(), "matchState": state}])))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but some components were unrecognized by Nexus IQ."
    assert row(report)["assessment"]["detailAssessmentComplete"] is False


@pytest.mark.parametrize("state", ["exact", "similar", " Exact "])
def test_a_known_match_state_without_issues_is_clean(state: str, serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq([{**component(), "matchState": state}])))
    assert report["scan"]["status"] == "SCANNED"
    assert row(report)["assessment"]["detailAssessmentComplete"] is True


@pytest.mark.parametrize("data", [None, {}, {"securityIssues": None}, {"securityIssues": {"reference": "X"}}, "text"])
def test_a_known_component_without_security_data_is_not_clean(data: object, serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq([{**component(), "securityData": data}])))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but the security data of 1 component could not be read in full."
    assert row(report)["assessment"]["queryComplete"] is False


@pytest.mark.parametrize("unreadable", [{"severity": 9.8}, issue(""), issue(" "), "CVE-2026-0002", None])
def test_an_issue_without_a_reference_is_not_dropped_silently(unreadable: object, serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq([component("lib", "1.0.0", issue(), unreadable)], [detail()]))
    report = scan(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but the security data of 1 component could not be read in full."
    assert row(report)["assessment"]["queryComplete"] is False
    assert ids(report) == ["CVE-2026-0001"]


# --- batches ---------------------------------------------------------------------------------------------------------

MANY = tuple(Package(f"package-{n}", "1", None) for n in range(250))


def test_packages_are_asked_for_in_batches_of_one_hundred(serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq(echo=True))
    report = scan(server, *MANY)
    sent = [json.loads(body)["components"] for _method, _path, _headers, body in server.requests]
    assert [len(batch) for batch in sent] == [100, 100, 50]
    assert report["scan"]["status"] == "SCANNED"
    assert report["scan"]["packagesScanned"] == 250


def test_a_later_batch_that_fails_is_partial(serve: Serve, scan: Scan) -> None:
    iq = NexusIq(echo=True)
    server = serve(lambda handler: (iq if len(server.requests) < 2 else reply(b"", 429))(handler))
    report = scan(server, *MANY)
    note = f"{NAME} component details query returned HTTP 429 (rate limit exceeded)."
    assert len(server.requests) == 2
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but 150 component queries were not completed. {note}"
    assert report["scan"]["packagesScanned"] == 100
    assert row(report, "package-99")["assessment"]["detailAssessmentComplete"] is True
    assert row(report, "package-100")["assessment"]["queryComplete"] is False


def test_a_reordered_batch_does_not_stop_the_next_one(serve: Serve, scan: Scan) -> None:
    iq = NexusIq(echo=True)
    server = serve(lambda handler: iq(handler, backwards=len(server.requests) == 2))
    report = scan(server, *MANY)
    assert report["scan"]["message"] == f"{DONE}, but 100 component queries were not completed. {UNORDERED}"
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["packagesScanned"] == 150
    assert row(report, "package-100")["assessment"]["queryComplete"] is False
    assert row(report, "package-200")["assessment"]["detailAssessmentComplete"] is True


def test_a_refused_batch_after_a_reordered_one_counts_both(serve: Serve, scan: Scan) -> None:
    iq = NexusIq(echo=True)

    def answer(handler: BaseHTTPRequestHandler) -> None:
        sent = len(server.requests)
        reply(b"", 429)(handler) if sent == 3 else iq(handler, backwards=sent == 2)

    server = serve(answer)
    message = scan(server, *MANY)["scan"]["message"]
    assert message.startswith(f"{DONE}, but 150 component queries were not completed. ")
    assert message.endswith("returned HTTP 429 (rate limit exceeded).")


def test_an_answer_above_five_mebibytes_is_an_error_that_says_so(serve: Serve, scan: Scan) -> None:
    server = serve(reply(b'{"a": "' + b"x" * (5 * 1024 * 1024) + b'"}'))
    report = scan(server)
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{FAILED} component details query returned more than 5242880 bytes."


def test_the_package_limit_is_partial(serve: Serve, scan: Scan) -> None:
    report = scan(serve(NexusIq(echo=True)), LIB, OTHER, limits={"MAX_PACKAGES": "1"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but configured package or advisory limits were applied."
    assert row(report)["assessment"]["detailAssessmentComplete"] is True
    assert row(report, "other")["assessment"]["queryComplete"] is False


def test_the_deadline_in_a_later_batch_keeps_the_first(serve: Serve, scan: Scan) -> None:
    iq = NexusIq(echo=True)

    def answer(handler: BaseHTTPRequestHandler) -> None:
        if len(server.requests) > 1:
            time.sleep(3)
        iq(handler)

    server = serve(answer)
    report = scan(server, *MANY, limits={"SCAN_TIMEOUT": "2s"})
    assert report["scan"]["status"] == "PARTIAL"
    assert "but the scan deadline was reached; 150 component queries were not completed." in report["scan"]["message"]
    assert report["scan"]["packagesScanned"] == 100


# --- advisory details ------------------------------------------------------------------------------------------------


def test_details_are_fetched_at_the_same_time_once_per_advisory(serve: Serve, scan: Scan) -> None:
    both = threading.Barrier(2, timeout=5)  # breaks unless two requests wait at once
    iq = NexusIq(
        [component("lib", "1.0.0", issue("A-1"), issue("A-2"), issue("A-1")), component("other", "2.0", issue("A-1"))],
        [detail("A-1"), detail("A-2")],
    )

    def answer(handler: BaseHTTPRequestHandler) -> None:
        if handler.command == "GET":
            both.wait()
        iq(handler)

    server = serve(answer)
    report = scan(server, LIB, OTHER)
    assert report["scan"]["status"] == "SCANNED"
    assert sorted(path for _method, path, _headers, _body in server.requests[1:]) == [
        "/api/v2/vulnerabilities/A-1",
        "/api/v2/vulnerabilities/A-2",
    ]
    assert ids(report) == ["A-1", "A-2"]
    assert ids(report, "other") == ["A-1"]


@pytest.mark.parametrize(("reference", "requests"), [("a/b?c#d e", 2), ("../../admin", 1), ("..", 1)])
def test_a_reference_is_one_segment_of_the_path(reference: str, requests: int, serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq([component("lib", "1.0.0", issue(reference))], [detail(reference)]))
    report = scan(server)
    assert len(server.requests) == requests
    assert report["scan"]["status"] == ("SCANNED" if requests == 2 else "PARTIAL")
    assert ids(report) == [reference]
    assert unquote(server.requests[-1][1]).startswith("/api/v2/")


@pytest.mark.parametrize(
    "answered",
    [
        {},
        {"identifier": None, "vulnIds": ["CVE-2026-0001"], "description": None},
        {"identifier": "CVE-2026-0002", "vulnIds": ["CVE-2026-0002"], "description": "Another advisory"},
        {"identifier": 7, "description": "Text"},
    ],
    ids=str,
)
def test_a_detail_of_no_or_another_advisory_is_not_used(answered: dict[str, Any], serve: Serve, scan: Scan) -> None:
    server = serve(NexusIq([component("lib", "1.0.0", issue())], [answered], asked=["CVE-2026-0001"]))
    report = scan(server)
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        f"{DONE}, but 1 advisory detail fetch failed. "
        f"{NAME} advisory detail lookup did not return the requested advisory."
    )
    assert row(report)["vulnerabilities"][0]["summary"] == "CVE-2026-0001"


def test_a_detail_above_one_mebibyte_is_partial_and_says_so(serve: Serve, scan: Scan) -> None:
    large = detail(description="x" * (1024 * 1024))
    report = scan(serve(NexusIq([component("lib", "1.0.0", issue())], [large])))
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"].endswith("advisory detail lookup returned more than 1048576 bytes.")
    assert ids(report) == ["CVE-2026-0001"]


def test_the_advisory_limit_keeps_every_finding(serve: Serve, scan: Scan) -> None:
    listed = [issue(f"A-{n}") for n in range(3)]
    iq = NexusIq([component("lib", "1.0.0", *listed)], [detail(f"A-{n}") for n in range(3)])
    exact = scan(serve(iq), limits={"MAX_ADVISORIES": "3"})
    capped = scan(serve(iq), limits={"MAX_ADVISORIES": "2"})
    assert exact["scan"]["status"] == "SCANNED"
    assert capped["scan"]["status"] == "PARTIAL"
    assert capped["scan"]["message"] == f"{DONE}, but configured package or advisory limits were applied."
    assert ids(capped) == ["A-0", "A-1", "A-2"]
    assert row(capped)["assessment"]["detailAssessmentComplete"] is False


TOP_CVSS3 = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"  # 9.8


@pytest.mark.parametrize(
    ("listed", "answered", "expected"),
    [
        ({"severity": 5.0}, {"mainSeverity": {"vector": CVSS3}}, ("HIGH", 7.5, "3.1")),
        ({}, {"mainSeverity": {"vector": CVSS3}, "severityScores": [{"vector": CVSS4}]}, ("CRITICAL", 9.3, "4.0")),
        ({}, {"mainSeverity": {"vector": CVSS3}, "customData": {"cvssVector": CVSS4}}, ("CRITICAL", 9.3, "4.0")),
        (
            {},
            {"mainSeverity": {"vector": TOP_CVSS3}, "severityScores": [{"vector": CVSS4}]},
            ("CRITICAL", 9.3, "4.0"),
        ),
        ({}, {"mainSeverity": {"score": 4.2, "vector": "AV:N/AC:L"}}, ("MEDIUM", 4.2, None)),
        ({"severity": 3.1}, {"mainSeverity": {"score": 11}}, ("LOW", 3.1, None)),
        ({"severity": None, "threatCategory": "Severe"}, {}, ("HIGH", None, None)),
        ({"severity": 99, "threatCategory": "moderate"}, {}, ("MEDIUM", None, None)),
        ({"severity": None, "threatCategory": "new"}, {}, ("UNKNOWN", None, None)),
        ({"severity": None, "threatCategory": None}, {}, ("UNKNOWN", None, None)),
        ({"severity": 0, "threatCategory": "critical"}, {}, ("NONE", 0.0, None)),
    ],
)
def test_severity_and_score(
    listed: dict[str, Any], answered: dict[str, Any], expected: tuple[object, ...], serve: Serve, scan: Scan
) -> None:
    server = serve(NexusIq([component("lib", "1.0.0", issue(**listed))], [detail(**answered)]))
    found = only(scan(server))
    assert (found.get("severity"), found.get("score"), found.get("cvssVersion")) == expected


@pytest.mark.parametrize(
    ("texts", "shown"),
    [
        ({"explanationMarkdown": "Why"}, "Why"),
        ({"recommendationMarkdown": "What"}, "What"),
        ({"explanationMarkdown": " ", "recommendationMarkdown": None}, None),
    ],
)
def test_the_details_are_what_the_server_wrote(
    texts: dict[str, Any], shown: str | None, serve: Serve, scan: Scan
) -> None:
    server = serve(NexusIq([component("lib", "1.0.0", issue())], [detail(**texts)]))
    assert only(scan(server)).get("details", "no finding") == shown


def test_references_are_twenty_distinct_web_addresses(serve: Serve, scan: Scan) -> None:
    links = [{"url": "javascript:alert(1)"}, {"url": "https://e.org/0"}, "text", None]
    links += [{"url": f"https://e.org/{n}"} for n in range(30)]
    listed = [component("lib", "1.0.0", issue(url="https://e.org/first"))]
    server = serve(NexusIq(listed, [detail(vulnerabilityLink="https://e.org/first", advisories=links)]))
    shown = only(scan(server)).get("references", [])
    assert shown[:3] == ["https://e.org/first", "https://e.org/0", "https://e.org/1"]
    assert len(shown) == 20


def test_a_long_answer_is_read_in_linear_time() -> None:
    from sharpit.engine.collectors.vulns.nexus_iq_wire import read_components, read_detail

    def seconds(count: int) -> float:
        listed = [component("lib", "1.0.0", *(issue(f"A-{n}") for n in range(count)))]
        names = detail("A-1", vulnIds=[f"N-{n}" for n in range(count)], severityScores=[{"vector": CVSS3}] * count)
        best = 60.0
        for _ in range(5):
            started = time.perf_counter()
            read_components({"componentDetails": listed}, [coordinate("lib", "1.0.0")])
            read_detail(names, "A-1")
            best = min(best, time.perf_counter() - started)
        return best

    assert seconds(16_000) < 10 * seconds(4_000)  # four times the size; quadratic is sixteen


# BootUI VulnerabilityProvider.publicNetworkDefault: a private server is no consent to send identifiers to FIRST
@pytest.mark.parametrize(("enabled", "asked"), [("", []), ("false", []), ("true", ["CVE-2026-0001"])])
def test_epss_is_asked_only_when_it_is_switched_on(
    enabled: str, asked: list[str], serve: Serve, scan: Scan, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def scores(_self: EpssClient, cves: list[str], _deadline: object) -> EpssResult:
        calls.extend(cves)
        return EpssResult(dict.fromkeys(cves, (0.7, 0.8)), False)

    monkeypatch.setattr(EpssClient, "scores", scores)
    server = serve(NexusIq([component("lib", "1.0.0", issue())], [detail()]))
    report = scan(server, limits={"EPSS_ENABLED": enabled})
    assert report["scan"]["status"] == "SCANNED"
    assert calls == asked
    assert only(report).get("epssScore") == (0.7 if asked else None)


# --- failures --------------------------------------------------------------------------------------------------------

CAUSES = {
    401: f" (authentication failed; check {PREFIX}USERNAME and {PREFIX}TOKEN)",
    403: " (insufficient permissions for the configured user/token)",
    429: " (rate limit exceeded)",
    500: "",
}


# ported: NexusIqVulnerabilityProviderTests.validatesRequiredSettingsMasksSecretsAndHandlesAuthFailuresSafely
@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_a_refused_query_is_a_fixed_text(status: int, serve: Serve, scan: Scan) -> None:
    report = scan(serve(reply(b"Unauthorized iq-admin", status)), USERNAME="iq-admin")
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"] == f"{FAILED} component details query returned HTTP {status}{CAUSES[status]}."
    assert ids(report) == []


def test_a_redirect_with_the_credentials_is_refused(serve: Serve, scan: Scan) -> None:
    second = serve(reply(b"{}"))
    report = scan(serve(reply(b"", 307, Location=second.base_uri)))
    assert second.requests == []
    assert report["scan"]["status"] == "ERROR"
    assert report["scan"]["message"].startswith(f"{FAILED} component details query was redirected (HTTP 307).")


# --- what the server repeats -----------------------------------------------------------------------------------------


def test_no_form_of_the_credentials_reaches_the_report(serve: Serve, scan: Scan) -> None:
    user, token = "us/" + secrets.token_hex(4), "~~~???ö/" + secrets.token_hex(8)
    login = f"{user}:{token}"
    pair, url_safe = base64.b64encode(login.encode()).decode(), base64.urlsafe_b64encode(login.encode()).decode()
    assert {"+", "/", "="} < set(pair)
    forms = [token, pair, pair.rstrip("="), url_safe, url_safe.rstrip("="), login]
    forms += [quote(form, safe="") for form in forms]
    text = " | ".join([*forms, *map(str.upper, forms)])
    texts: dict[str, Any] = dict.fromkeys(("description", "explanationMarkdown", "recommendationMarkdown"), text)
    links = [{"url": f"https://e.org/{quote(form, safe='')}"} for form in forms]
    answered = detail(f"INT-{token}", vulnIds=[f"INT-{token}", *forms], advisories=links, **texts)
    listed = [
        component("lib", "1.0.0", issue(f"INT-{token}", threatCategory=token, url=f"https://e.org/?u={url_safe}"))
    ]
    shown = json.dumps(scan(serve(NexusIq(listed, [answered], asked=["INT-******"])), USERNAME=user, TOKEN=token))
    assert json.loads(shown)["scan"]["status"] == "SCANNED"
    assert [form for form in forms if json.dumps(form)[1:-1].lower() in shown.lower()] == []
