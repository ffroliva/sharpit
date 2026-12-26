"""Sonatype Nexus IQ, the suggested versions (BootUI ``NexusIqVulnerabilityProviderTests``).

The answers follow Sonatype's documentation of the application and component remediation APIs; none was recorded from a
real server.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest
from loopback import Serve, reply, serving
from nexusiq import (
    APPLICATION,
    NAME,
    PREFIX,
    NexusIq,
    Scan,
    change,
    component,
    detail,
    ids,
    issue,
    only,
    remediation,
    row,
)

from sharpit.engine.collectors.vulns.inventory import Package

DONE = f"Scan completed against {NAME}"
BILLING = {"id": APPLICATION, "publicId": "billing", "name": "Billing"}
LIB = "pkg:pypi/lib@1.0.0"


@pytest.fixture
def serve() -> Iterator[Serve]:
    with serving() as start:
        yield start


@pytest.fixture
def scan(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Scan:
    return Scan(tmp_state_dir, monkeypatch)


def iq(answer: Any = None, applications: object = (BILLING,)) -> NexusIq:
    """One advisory for ``lib``, and ``answer`` as its remediation."""
    remediations = {} if answer is None else {LIB: answer}
    listed = [component("lib", "1.0.0", issue())]
    known = applications if applications is None else list(applications)  # type: ignore[call-overload]
    return NexusIq(listed, [detail()], applications=known, remediations=remediations)


# ported: NexusIqVulnerabilityProviderTests.scansSonatypeComponentAndVulnerabilityDetailsWithCloudPrefixAndOptionalRemediation  # noqa: E501
def test_the_suggested_versions_belong_to_every_finding_of_the_package(serve: Serve, scan: Scan) -> None:
    identifier = {"format": "pypi", "coordinates": {"name": "jinja2", "version": "2.11.3", "extension": "whl"}}
    recommended = {
        "type": "recommended-non-breaking-with-dependencies",
        "data": {"component": {"componentIdentifier": identifier}},
    }
    older = change("2.9", "next-no-violations-with-dependencies", "jinja2")
    listed = [component("jinja2", "2.10", issue("A-1"), issue("A-2")), component("markupsafe", "2.0.1")]
    server = serve(
        NexusIq(
            listed,
            [detail("A-1"), detail("A-2")],
            prefix="/platform",
            applications=[BILLING],
            remediations={"pkg:pypi/jinja2@2.10": remediation(recommended, older)},
        )
    )
    packages = (Package("jinja2", "2.10", None), Package("markupsafe", "2.0.1", None))
    settings = {"BASE_URI": server.base_uri + "/platform/", "APPLICATION_ID": "billing", "STAGE_ID": "build"}
    report = scan(server, *packages, **settings)
    assert report["scan"]["status"] == "SCANNED"
    assert report["scan"]["message"] == f"{DONE}."
    found = row(report, "jinja2")["vulnerabilities"]
    assert [(entry["fixedVersions"], entry["fixAvailable"]) for entry in found] == [(["2.11.3"], True)] * 2
    assert row(report, "jinja2")["assessment"]["detailAssessmentComplete"] is True
    lookup, asked = server.requests[-2:]
    assert lookup[:2] == ("GET", "/platform/api/v2/applications?publicId=billing")
    path = f"/platform/api/v2/components/remediation/application/{APPLICATION}?stageId=build"
    assert asked[:2] == ("POST", path)
    assert json.loads(asked[3]) == {"packageUrl": "pkg:pypi/jinja2@2.10"}


def test_the_stage_is_optional_and_both_values_are_encoded(serve: Serve, scan: Scan) -> None:
    odd = {**BILLING, "publicId": "a b&c=d"}
    plain = serve(iq(remediation(), [odd]))
    report = scan(plain, APPLICATION_ID="a b&c=d")
    assert report["scan"]["status"] == "SCANNED"
    assert [path for _method, path, _headers, _body in plain.requests[-2:]] == [
        "/api/v2/applications?publicId=a%20b%26c%3Dd",
        f"/api/v2/components/remediation/application/{APPLICATION}",
    ]
    staged = serve(iq(remediation(), [odd]))
    scan(staged, APPLICATION_ID="a b&c=d", STAGE_ID="x&y z")
    assert staged.requests[-1][1].endswith("?stageId=x%26y%20z")


@pytest.mark.parametrize("vulnerable", [True, False])
def test_nothing_is_asked_without_an_application_or_a_finding(vulnerable: bool, serve: Serve, scan: Scan) -> None:
    issues = [issue()] if vulnerable else []
    server = serve(NexusIq([component("lib", "1.0.0", *issues)], [detail()], applications=[BILLING]))
    report = scan(server, STAGE_ID="build", **({} if vulnerable else {"APPLICATION_ID": "billing"}))
    assert report["scan"]["status"] == "SCANNED"
    assert [path for _method, path, _headers, _body in server.requests if "applications" in path] == []


# --- the application -------------------------------------------------------------------------------------------------

UNKNOWN = f"the application of {PREFIX}APPLICATION_ID was not found and remediation versions were skipped."
LOOKUP = "the Nexus IQ remediation lookup failed."
NOT_REQUESTED = f"{LOOKUP} {NAME} did not return exactly one usable application with the configured id."
OTHER = {"id": "ffff", "publicId": "other"}


@pytest.mark.parametrize(
    ("applications", "reason"),
    [
        ([], UNKNOWN),
        ([BILLING, BILLING], NOT_REQUESTED),
        ([BILLING, {**BILLING, "id": "ffff"}], NOT_REQUESTED),
        ([OTHER], NOT_REQUESTED),
        ([OTHER, {**OTHER, "publicId": "Billing"}], NOT_REQUESTED),
        ([{"id": APPLICATION}], NOT_REQUESTED),
        ([{"publicId": "billing"}], NOT_REQUESTED),
        ([{**BILLING, "id": "../../users"}], NOT_REQUESTED),
        ([None], NOT_REQUESTED),
        (None, f"{LOOKUP} {NAME} application lookup returned HTTP 404."),
    ],
    ids=str,
)
def test_an_application_that_is_not_clear_is_never_asked(
    applications: object, reason: str, serve: Serve, scan: Scan
) -> None:
    server = serve(iq(remediation(change("2.0")), applications))
    report = scan(server, APPLICATION_ID="billing")
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but {reason}"
    assert [path for _method, path, _headers, _body in server.requests if "remediation" in path] == []
    assert ids(report) == ["CVE-2026-0001"]
    assert (only(report).get("fixedVersions"), only(report).get("fixAvailable")) == ([], False)
    assert row(report)["assessment"]["detailAssessmentComplete"] is False


@pytest.mark.parametrize("applications", [[BILLING, OTHER], [OTHER, None, BILLING]], ids=["first", "last"])
def test_the_one_application_with_the_configured_id_is_used(
    applications: list[object], serve: Serve, scan: Scan
) -> None:
    report = scan(serve(iq(remediation(change("2.0")), applications)), APPLICATION_ID="billing")
    assert report["scan"]["message"] == f"{DONE}."
    assert only(report).get("fixedVersions") == ["2.0"]


NAMES = "severity type next no https ci id component a url admin java requests exact pypi securityIssues billing 1.0"


@pytest.mark.parametrize("user", NAMES.split())
def test_a_user_name_that_is_in_the_answer_changes_nothing(user: str, serve: Serve, scan: Scan) -> None:
    text = f"The admin api of java and requests: {NAMES}"
    vector = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"
    answered = detail(
        description=text, mainSeverity={"vector": vector}, advisories=[{"url": "https://e.org/admin/requests"}]
    )
    asked = {"pkg:pypi/requests@1.0": remediation(change("2.0", name="requests"))}
    listed = [component("requests", "1.0", issue(url="https://e.org/java"))]
    server = serve(NexusIq(listed, [answered], applications=[BILLING], remediations=asked))
    package = Package("requests", "1.0", None)
    neutral = scan(server, package, APPLICATION_ID="billing", USERNAME="zqx-neutral")
    report = scan(server, package, APPLICATION_ID="billing", USERNAME=user)
    assert (report["scan"]["status"], report["scan"]["message"]) == ("SCANNED", f"{DONE}.")
    assert report["dependencies"] == neutral["dependencies"]
    found = row(report, "requests")["vulnerabilities"][0]
    assert (found["score"], found["fixedVersions"], found["summary"]) == (9.8, ["2.0"], text)


@pytest.mark.parametrize("name", ["APPLICATION_ID", "STAGE_ID"])
def test_an_id_with_a_control_character_is_refused(name: str, scan: Scan) -> None:
    service = scan.service(BASE_URI="https://iq.internal", **{"APPLICATION_ID": "billing", name: "a\nb"})
    reason = f"is disabled because {PREFIX}{name} contains a control character or invalid text."
    assert service.report()["scan"]["message"] == f"{NAME} scanning {reason}"


# --- the versions ----------------------------------------------------------------------------------------------------

TYPES = (
    "recommended-non-breaking-with-dependencies",
    "recommended-non-breaking",
    "next-no-violations-with-dependencies",
    "next-no-violations",
    "next-non-failing-with-dependencies",
    "next-non-failing",
)


def versions(scan: Scan, serve: Serve, *changes: object) -> Any:
    report = scan(serve(iq(remediation(*changes))), APPLICATION_ID="billing")
    assert report["scan"]["status"] == "SCANNED"
    return only(report).get("fixedVersions")


def test_the_six_types_are_read_and_no_other(serve: Serve, scan: Scan) -> None:
    known = [change(f"1.{n + 1}", kind) for n, kind in enumerate(TYPES)]
    others = [change("9.1", "golden-version"), {**change("9.2"), "type": None}, "text", {"type": TYPES[0]}]
    assert versions(scan, serve, *others, *reversed(known)) == ["1.1", "1.2", "1.3", "1.4", "1.5", "1.6"]


def test_at_most_ten_versions_are_listed_in_their_order(serve: Serve, scan: Scan) -> None:
    listed = [change(f"1.{n}") for n in (12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1)]
    assert versions(scan, serve, *listed) == [f"1.{n}" for n in range(1, 11)]


@pytest.mark.parametrize(
    ("installed", "suggested", "expected"),
    [
        ("1.9", "1.10", ["1.10"]),
        ("1.10", "1.9", []),
        ("1.0", "1.0.0", []),
        ("1.0", "1.0.post1", ["1.0.post1"]),
        ("1.0", "1.0rc1", []),
        ("1.0", "1!0.1", ["1!0.1"]),
        ("1.0", "latest", []),
        ("1.0", "", []),
    ],
)
def test_only_a_newer_version_is_a_fix(
    installed: str, suggested: str, expected: list[str], serve: Serve, scan: Scan
) -> None:
    listed = [component("lib", installed, issue())]
    remediations = {f"pkg:pypi/lib@{installed}": remediation(change(suggested))}
    server = serve(NexusIq(listed, [detail()], applications=[BILLING], remediations=remediations))
    report = scan(server, Package("lib", installed, None), APPLICATION_ID="billing")
    assert only(report).get("fixedVersions") == expected
    assert only(report).get("fixAvailable") is bool(expected)
    assert report["scan"]["status"] == "SCANNED"


def test_a_version_of_another_package_is_no_fix(serve: Serve, scan: Scan) -> None:
    npm = {"type": TYPES[0], "data": {"component": {"packageUrl": "pkg:npm/lib@3.0"}}}
    assert versions(scan, serve, change("2.0", name="other"), npm, change("1.5", name="Lib")) == ["1.5"]


# --- failures --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [None, {}, {"remediation": None}, {"remediation": {"versionChanges": {}}}])
def test_a_failed_lookup_keeps_the_finding(answer: Any, serve: Serve, scan: Scan) -> None:
    report = scan(serve(iq(answer)), APPLICATION_ID="billing")
    cause = (
        f"{NAME} component remediation lookup returned HTTP 404."
        if answer is None
        else f"{NAME} response did not contain a versionChanges array."
    )
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but 1 remediation lookup failed. {cause}"
    assert ids(report) == ["CVE-2026-0001"]
    assert row(report)["assessment"]["detailAssessmentComplete"] is False


def test_the_advisory_limit_bounds_the_lookups(serve: Serve, scan: Scan) -> None:
    names = ("a", "b", "c")
    listed = [component(name, "1.0", issue("A-1")) for name in names]
    remediations = {f"pkg:pypi/{name}@1.0": remediation(change("2.0", name=name)) for name in names}
    server = serve(NexusIq(listed, [detail("A-1")], applications=[BILLING], remediations=remediations))
    packages = [Package(name, "1.0", None) for name in names]
    report = scan(server, *packages, APPLICATION_ID="billing", limits={"MAX_ADVISORIES": "2"})
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"{DONE}, but configured package or advisory limits were applied."
    assert [row(report, name)["vulnerabilities"][0]["fixedVersions"] for name in names] == [["2.0"], ["2.0"], []]
    assert [row(report, name)["assessment"]["detailAssessmentComplete"] for name in names] == [True, True, False]


@pytest.mark.parametrize("fault", [False, True], ids=["answered", "refused"])
def test_lookups_overlap_and_the_order_of_the_answers_does_not_matter(fault: bool, serve: Serve, scan: Scan) -> None:
    both = threading.Barrier(2, timeout=5)  # breaks unless two requests wait at once
    second = threading.Event()
    listed = [component(name, "1.0", issue("A-1")) for name in "ab"]
    versions = {"a": "2.0", "b": "3.0"}
    remediations = {f"pkg:pypi/{name}@1.0": remediation(change(new, name=name)) for name, new in versions.items()}
    iq = NexusIq(listed, [detail("A-1")], applications=[BILLING], remediations=remediations)

    def answer(handler: BaseHTTPRequestHandler) -> None:
        if "remediation" not in handler.path:
            return iq(handler)
        both.wait()
        first = b"pypi/a@" in handler.sent  # type: ignore[attr-defined]
        if first:
            second.wait(5)
        (reply(b"", 403 if first else 429) if fault else iq)(handler)
        second.set()

    report = scan(serve(answer), *(Package(name, "1.0", None) for name in "ab"), APPLICATION_ID="billing")
    denied = "insufficient permissions for the configured user/token"
    cause = f"{NAME} component remediation lookup returned HTTP 403 ({denied})."
    assert report["scan"]["message"] == (f"{DONE}, but 2 remediation lookups failed. {cause}" if fault else f"{DONE}.")
    shown = [row(report, name)["vulnerabilities"][0]["fixedVersions"] for name in "ab"]
    assert shown == ([[], []] if fault else [["2.0"], ["3.0"]])


def test_no_form_of_the_login_reaches_the_report(serve: Serve, scan: Scan) -> None:
    token = secrets.token_hex(17)
    listed = remediation(change(f"2.0+{token}"), change("3.0"))
    server = serve(iq(listed))
    report = scan(server, APPLICATION_ID="billing", TOKEN=token)
    assert only(report).get("fixedVersions") == ["3.0"]
    assert token not in json.dumps(report)


def test_an_answer_above_one_mebibyte_is_partial_and_says_so(serve: Serve, scan: Scan) -> None:
    small = iq()

    def answer(handler: BaseHTTPRequestHandler) -> None:
        large = "remediation" in handler.path
        (reply(b'{"a": "' + b"x" * (1024 * 1024) + b'"}') if large else small)(handler)

    report = scan(serve(answer), APPLICATION_ID="billing")
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"].endswith("component remediation lookup returned more than 1048576 bytes.")
