"""VulnerabilityService (port of BootUI ``VulnerabilitiesController`` and the scan half of ``OsvVulnerabilityScanner``:
``scan``, ``fetchVulnerabilities``, ``enrich``, ``applyEpss``, ``scanMessage``; plus ``DependencyReports`` ordering,
evidence and ``applyDismissals``).

The real OSV and EPSS clients run against a fake opener routed by URL, so no socket is ever opened.
"""

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import sharpit.engine.collectors.vulns.service as vuln_service
from conftest import SideEffectGuard, golden
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.inventory import InventoryRead, Package
from sharpit.engine.collectors.vulns.osv import ADVISORY_MAX_BYTES, OsvClient
from sharpit.engine.collectors.vulns.provider import ScanOutcome
from sharpit.engine.collectors.vulns.service import OPERATION, VulnerabilityService, _valid_withdrawal  # pyright: ignore[reportPrivateUsage]
from sharpit.engine.collectors.vulns.vex import CycloneDxVexFile, VulnerabilityTriage
from sharpit.engine.singleflight import ActionBusy, SingleFlight
from sharpit.settings import SharpitSettings
from vulns.vulnfakes import FakeOpener, Reply, fixture_text

JINJA = Package("jinja2", "3.1.3", None)
FLASK = Package("flask", "3.0.0", None)
NO_EPSS: Reply = (200, '{"data": []}')
VULN_KEYS = {
    "id",
    "summary",
    "details",
    "severity",
    "score",
    "cvssVersion",
    "aliases",
    "references",
    "fixedVersions",
    "fixAvailable",
    "epssScore",
    "epssPercentile",
    "dismissed",
    "triage",
    "advisorySymbols",  # BootUI 2.2.0 additions (contract 0.4 drift §7)
    "advisorySymbolSource",
    "runtimeReach",
}
# keys BootUI 2.2.0 added over the 1.x golden these shape tests compare against (lane D4)
ADDED_2_2_0: dict[str, set[str]] = {
    "report": {"runtimeReach"},
    "coverage": {"archivesFirstParty", "firstPartyArchives", "firstPartyArchivesTruncated"},
    "dependency": {"runtimeReach", "license"},
}


def advisory(vuln_id: str, pkg: Package, severity: str = "HIGH", aliases: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "id": vuln_id,
        "aliases": list(aliases),
        "database_specific": {"severity": severity},
        "affected": [{"package": {"ecosystem": "PyPI", "name": pkg.name}, "versions": [pkg.version]}],
    }


class FakeOsv:
    """Routes requests by URL: querybatch from ``ids`` (or the queued ``query`` replies), advisories from ``docs``."""

    def __init__(self, ids: dict[str, list[str]] | None = None, docs: dict[str, Any] | None = None) -> None:
        self.ids = ids or {}
        self.docs = docs or {}
        self.query: list[Reply] = []
        self.epss: Reply = NO_EPSS
        self.release: threading.Event | None = None  # when set, querybatch blocks until released (max 2 s)
        self.opener = FakeOpener(self)

    def __call__(self, request: urllib.request.Request) -> Reply:
        path = urllib.parse.urlsplit(request.full_url).path
        if path == "/v1/querybatch":
            if self.release is not None:
                self.release.wait(2.0)
            if self.query:
                return self.query.pop(0)
            queries = json.loads(request.data)["queries"]  # type: ignore[arg-type]
            results = [{"vulns": [{"id": i} for i in self.ids.get(q["package"]["name"], [])]} for q in queries]
            return 200, json.dumps({"results": results})
        if path.startswith("/v1/vulns/"):
            doc = self.docs.get(urllib.parse.unquote(path.removeprefix("/v1/vulns/")))
            if doc is None:
                return 404, "{}"
            if isinstance(doc, BaseException):
                return doc
            return 200, doc if isinstance(doc, str) else json.dumps(doc)
        assert path == "/data/v1/epss", path
        return self.epss

    def paths(self) -> list[str]:
        return [urllib.parse.urlsplit(r.full_url).path for r in self.opener.requests]


def service(
    osv: FakeOsv,
    packages: list[Package] | InventoryRead,
    state_dir: Path,
    flight: SingleFlight | None = None,
    **settings: Any,
) -> VulnerabilityService:
    configured = SharpitSettings(**settings)
    timeout = configured.vulnerabilities_request_timeout
    return VulnerabilityService(
        configured,
        OsvClient("http://osv.test", timeout, osv.opener),
        EpssClient("http://epss.test", timeout, osv.opener),
        lambda: packages if isinstance(packages, InventoryRead) else list(packages),
        DismissalStore(state_dir),
        flight or SingleFlight(),
    )


def fixture_osv() -> FakeOsv:
    osv = FakeOsv(
        docs={
            "GHSA-h75v-3vvj-5mfj": fixture_text("osv/GHSA-h75v-3vvj-5mfj.json"),
            "PYSEC-2017-9999": fixture_text("osv/PYSEC-2017-9999.json"),
        }
    )
    osv.query = [(200, fixture_text("osv/querybatch.json"))]
    osv.epss = (200, fixture_text("epss/CVE-2024-34064.json"))
    return osv


def dep(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(d for d in report["dependencies"] if d["artifactId"] == name)


class _DeadlineClock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class _TricklingResponse:
    status = 200

    def __init__(self, clock: _DeadlineClock) -> None:
        self.clock = clock
        self.timeouts: list[float] = []
        self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=self))
        self.read1_calls = 0
        self.read_calls = 0
        self.body_read = False
        self.closed = False

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    def read1(self, _size: int = -1) -> bytes:
        self.read1_calls += 1
        self.clock.now += 1.0
        return b'{"res'

    def read(self, _size: int = -1) -> bytes:
        self.read_calls += 1
        if self.body_read:
            return b""
        self.body_read = True
        return b'{"results":[{}]}'

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_TricklingResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _ResponseOpener:
    def __init__(self, response: _TricklingResponse) -> None:
        self.response = response

    def open(self, *_args: Any, **_kwargs: Any) -> _TricklingResponse:
        return self.response


def test_get_never_network(no_side_effects: SideEffectGuard, tmp_state_dir: Path):
    osv = FakeOsv()
    svc = service(osv, [JINJA], tmp_state_dir)
    report = svc.report()
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert svc.report() == report
    assert osv.opener.requests == []


# ported: DependencyReportsTests.applyDismissalsMarksTheMatchingVulnerabilityAndRecomputesEveryDependentCount
def test_vex_triage_overrides_legacy_dismissal_and_recomputes_counts(tmp_state_dir: Path):
    key = "V-known::pypi:jinja2"
    vex_path = tmp_state_dir / "vex.json"
    osv = FakeOsv(ids={"jinja2": ["V-known"]}, docs={"V-known": advisory("V-known", JINJA)})
    svc = service(
        osv, [JINJA], tmp_state_dir, vulnerabilities_vex_file=str(vex_path), vulnerabilities_epss_enabled=False
    )
    svc.scan()
    svc.dismissals.add(key)

    legacy = svc.report()["dependencies"][0]["vulnerabilities"][0]
    assert legacy.get("triage", {}).get("state") == "DISMISSED"
    assert legacy["dismissed"] is True

    CycloneDxVexFile(vex_path).set(key, VulnerabilityTriage("FALSE_POSITIVE"))
    suppressed = svc.report()
    finding = suppressed["dependencies"][0]["vulnerabilities"][0]
    assert finding.get("triage", {}).get("state") == "FALSE_POSITIVE"
    assert finding["dismissed"] is True
    assert suppressed["dependencies"][0]["vulnerabilityCount"] == 0
    assert suppressed["scan"]["vulnerabilitiesFound"] == 0

    CycloneDxVexFile(vex_path).set(key, VulnerabilityTriage("CONFIRMED"))
    confirmed = svc.report()
    finding = confirmed["dependencies"][0]["vulnerabilities"][0]
    assert finding.get("triage", {}).get("state") == "CONFIRMED"
    assert finding["dismissed"] is False
    assert confirmed["dependencies"][0]["vulnerabilityCount"] == 1


@pytest.mark.parametrize("key", ["GHSA-ab/cd::pypi:x"])
def test_triage_keys_accepted_by_vex_do_not_fail_legacy_dismissal_cleanup(tmp_state_dir: Path, key: str):
    svc = service(
        FakeOsv(),
        [],
        tmp_state_dir,
        vulnerabilities_epss_enabled=False,
        vulnerabilities_vex_file=str(tmp_state_dir / "triage.vex.json"),
    )
    set_error = None

    try:
        svc.set_triage(key, VulnerabilityTriage("CONFIRMED"))
    except Exception as exc:  # turn the historical cleanup exception into a behavioural assertion
        set_error = exc

    assert set_error is None
    assert key in svc.vex.decisions()
    clear_error = None

    try:
        svc.clear_triage(key)
    except Exception as exc:
        clear_error = exc

    assert clear_error is None
    assert key not in svc.vex.decisions()


def test_not_scanned_shape_matches_golden_keys(tmp_state_dir: Path):
    expected = golden("vulnerabilities")
    report = service(FakeOsv(), [JINJA, FLASK], tmp_state_dir).report()
    assert report.keys() == expected.keys() | ADDED_2_2_0["report"]
    for key in ("scan", "coverage", "evidence"):
        assert report[key].keys() == expected[key].keys() | ADDED_2_2_0.get(key, set()), key
    assert report["dependencies"][0].keys() == expected["dependencies"][0].keys() | ADDED_2_2_0["dependency"]
    assert report["dependencies"][0]["assessment"] == {
        "queryComplete": False,
        "detailAssessmentComplete": False,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    assert [c["severity"] for c in report["severityCounts"]] == [c["severity"] for c in expected["severityCounts"]]
    assert report["scan"] == {
        "scanner": "OSV.dev",
        "status": "NOT_SCANNED",
        "message": expected["scan"]["message"],
        "scannedAt": None,
        "packagesScanned": 0,
        "packagesSkipped": 0,
        "vulnerabilitiesFound": 0,
    }
    assert report["evidence"] == expected["evidence"]
    assert (report["scanningEnabled"], report["total"], report["vulnerable"]) == (True, 2, 0)
    assert report["dependencies"][0] | {"assessment": None} == {
        "groupId": "pypi",
        "artifactId": "flask",
        "version": "3.0.0",
        "packageName": "flask",
        "source": "importlib.metadata",
        "vulnerabilityCount": 0,
        "highestSeverity": "NONE",
        "vulnerabilities": [],
        "assessment": None,
        "runtimeReach": None,
        "license": {"entries": [], "incomplete": False},
    }


# ported: OsvVulnerabilityScannerTests.enrichesDependenciesWithOsvAdvisories
# ported: OsvVulnerabilityScannerTests.epssEnrichesCveAliasedVulnerabilityWithProbabilityAndPercentile
def test_scan_report_shape_matches_golden_keys(tmp_state_dir: Path):
    expected = golden("vulnerabilities")
    osv = fixture_osv()
    report = service(osv, [JINJA, FLASK], tmp_state_dir).scan()
    assert report.keys() == expected.keys() | ADDED_2_2_0["report"]
    for key in ("scan", "coverage", "evidence"):
        assert report[key].keys() == expected[key].keys() | ADDED_2_2_0.get(key, set()), key
    jinja = dep(report, "jinja2")
    assert jinja.keys() == expected["dependencies"][0].keys() | ADDED_2_2_0["dependency"]
    assert all(v.keys() == VULN_KEYS for v in jinja["vulnerabilities"])
    scan = report["scan"]
    assert scan["status"] == "SCANNED"
    assert scan["message"] == (
        "Scan completed against OSV.dev."
        " EPSS: 1 of 1 requested CVEs have scores; remaining CVEs have no available data."
    )
    assert isinstance(scan["scannedAt"], int)
    assert scan["scannedAt"] > 0
    assert (scan["packagesScanned"], scan["packagesSkipped"], scan["vulnerabilitiesFound"]) == (2, 0, 1)
    assert (report["total"], report["vulnerable"]) == (2, 1)
    assert {c["severity"]: c["count"] for c in report["severityCounts"]} == {
        "CRITICAL": 0,
        "HIGH": 0,
        "MEDIUM": 1,
        "LOW": 0,
        "UNKNOWN": 0,
        "NONE": 0,
    }
    assert [d["artifactId"] for d in report["dependencies"]] == ["jinja2", "flask"]
    assert jinja["assessment"] == {
        "queryComplete": True,
        "detailAssessmentComplete": True,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    assert (jinja["vulnerabilityCount"], jinja["highestSeverity"]) == (1, "MEDIUM")
    (ghsa,) = jinja["vulnerabilities"]  # PYSEC-2017-9999 is withdrawn, so it is dropped
    assert (ghsa["id"], ghsa["severity"], ghsa["score"]) == ("GHSA-h75v-3vvj-5mfj", "MEDIUM", 5.4)
    assert (ghsa["fixedVersions"], ghsa["fixAvailable"]) == (["3.1.4"], True)
    assert (ghsa["epssScore"], ghsa["epssPercentile"], ghsa["dismissed"]) == (0.00045, 0.16372, False)
    assert report["evidence"] == {"usable": True, "coverageComplete": True, "limitations": []}
    assert osv.paths().count("/data/v1/epss") == 1


# ported: OsvVulnerabilityScannerTests.ordersVulnerabilitiesBySeverityRankNotAlphabetically
def test_ordering_as_bootui(tmp_state_dir: Path):
    zeta, alpha = Package("zeta", "1.0", None), Package("alpha", "1.0", None)
    beta9, beta10, gamma = Package("beta", "1.9", None), Package("beta", "1.10", None), Package("gamma", "2.0", None)
    osv = FakeOsv(
        ids={"zeta": ["V-B", "V-A", "V-C"], "beta": ["V-BETA"], "gamma": ["V-GAMMA"]},
        docs={
            "V-A": advisory("V-A", zeta, "CRITICAL"),
            "V-B": advisory("V-B", zeta, "LOW"),
            "V-C": advisory("V-C", zeta, "CRITICAL"),
            "V-BETA": {
                **advisory("V-BETA", beta9),
                "affected": [{"package": {"ecosystem": "PyPI", "name": "beta"}, "versions": ["1.9", "1.10"]}],
            },
            "V-GAMMA": advisory("V-GAMMA", gamma),
        },
    )
    svc = service(osv, [alpha, gamma, beta10, zeta, beta9], tmp_state_dir)
    report = svc.scan()
    order = [(d["packageName"], d["version"]) for d in report["dependencies"]]
    assert order == [("zeta", "1.0"), ("beta", "1.9"), ("beta", "1.10"), ("gamma", "2.0"), ("alpha", "1.0")]
    assert [v["id"] for v in dep(report, "zeta")["vulnerabilities"]] == ["V-A", "V-C", "V-B"]

    svc.dismissals.add("V-A::pypi:zeta")
    zeta_dto = dep(svc.report(), "zeta")
    assert [v["id"] for v in zeta_dto["vulnerabilities"]] == ["V-C", "V-B", "V-A"]
    assert zeta_dto["highestSeverity"] == "CRITICAL"


# ported: OsvVulnerabilityScannerTests.epssFailureDoesNotDegradeScanStatusOrDiscardOsvResults
def test_epss_failure_keeps_osv(tmp_state_dir: Path):
    osv = fixture_osv()
    osv.epss = (500, "{}")
    report = service(osv, [JINJA, FLASK], tmp_state_dir).scan()
    assert report["scan"]["status"] == "SCANNED"
    assert report["scan"]["message"].endswith(
        " EPSS: 0 of 1 requested CVEs have scores; enrichment was incomplete or unavailable."
    )
    assert [v["epssScore"] for v in dep(report, "jinja2")["vulnerabilities"]] == [None]
    assert dep(report, "jinja2")["vulnerabilityCount"] == 1


# ported: OsvVulnerabilityScannerTests.epssDisabledSkipsTheEpssRequestEntirely
def test_epss_disabled_skips_request(tmp_state_dir: Path):
    osv = fixture_osv()
    report = service(osv, [JINJA, FLASK], tmp_state_dir, vulnerabilities_epss_enabled=False).scan()
    assert report["scan"]["message"] == "Scan completed against OSV.dev."
    assert "/data/v1/epss" not in osv.paths()


# ported: OsvVulnerabilityScannerTests.reportsErrorWithoutDroppingDependencyInventory
def test_osv_failure_reports_status_and_releases_lock(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    osv.query = [(503, "busy")]
    svc = service(osv, [JINJA, FLASK], tmp_state_dir)
    failed = svc.scan()
    assert failed["scan"]["status"] == "ERROR"
    assert failed["scan"]["message"] == "OSV scan failed: OSV query returned HTTP 503"
    assert failed["total"] == 2
    assert failed["dependencies"][0]["vulnerabilities"] == []
    assert failed["evidence"] == {
        "usable": False,
        "coverageComplete": False,
        "limitations": ["Assessment evidence is unavailable."],
    }
    assert svc.report()["scan"]["status"] == "ERROR"  # ERROR is cached

    again = svc.scan()  # the single-flight lock was released
    assert again["scan"]["status"] == "SCANNED"
    assert svc.report()["scan"]["status"] == "SCANNED"


# ported: OsvVulnerabilityScannerTests.retainsValidatedPagesWhenLaterPaginationFails
def test_partial_on_failed_query(tmp_state_dir: Path):
    osv = FakeOsv(docs={"V-1": advisory("V-1", JINJA)})
    osv.query = [
        (200, json.dumps({"results": [{"vulns": [{"id": "V-1"}], "next_page_token": "t"}, {}]})),
        (503, "busy"),
    ]
    report = service(osv, [JINJA, FLASK], tmp_state_dir).scan()
    scan = report["scan"]
    assert scan["status"] == "PARTIAL"
    assert scan["message"] == "Scan completed against OSV.dev, but 1 package query was not completed."
    assert scan["packagesScanned"] == 1
    assert dep(report, "jinja2")["assessment"] == {
        "queryComplete": False,
        "detailAssessmentComplete": False,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    assert [v["id"] for v in dep(report, "jinja2")["vulnerabilities"]] == ["V-1"]  # the validated page is kept
    assert dep(report, "flask")["assessment"] == {
        "queryComplete": True,
        "detailAssessmentComplete": True,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    assert "Some dependency queries were not completed." in report["evidence"]["limitations"]


# ported: OsvVulnerabilityScannerTests.degradesToPartialWhenOsvPaginationExceedsTheSafetyBound
def test_partial_on_truncated_pagination(tmp_state_dir: Path):
    osv = FakeOsv()
    osv.query = [(200, json.dumps({"results": [{"next_page_token": "again"}]}))] * 20
    report = service(osv, [JINJA], tmp_state_dir).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == (
        "Scan completed against OSV.dev, but some advisories were paginated and not fully fetched; "
        "1 package query was not completed."
    )


def test_disabled_not_cached(no_side_effects: SideEffectGuard, tmp_state_dir: Path):
    osv = FakeOsv()
    svc = service(osv, [JINJA], tmp_state_dir, vulnerabilities_osv_enabled=False)
    report = svc.scan()
    assert report["scanningEnabled"] is False
    assert report["scan"]["status"] == "DISABLED"
    assert report["scan"]["message"] == (
        "OSV scanning is disabled. Set SHARPIT_VULNERABILITIES_OSV_ENABLED=true to allow on-demand scans."
    )
    after = svc.report()
    assert (after["scan"]["status"], after["scanningEnabled"]) == ("NOT_SCANNED", False)
    assert osv.opener.requests == []


def test_running_scan_is_busy_then_cached(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    osv.release = threading.Event()
    svc = service(osv, [JINJA], tmp_state_dir)
    running = threading.Thread(target=svc.scan)  # stands in for a caller that stopped waiting (ToolGate timeout)
    running.start()
    try:
        while not osv.opener.requests:
            threading.Event().wait(0.01)
        with pytest.raises(ActionBusy) as busy:  # test_concurrent_scan_409 at the engine level
            svc.scan()
        assert busy.value.body()["activeOperation"] == OPERATION
        assert svc.report()["scan"]["status"] == "NOT_SCANNED"
    finally:
        osv.release.set()
        running.join(5)
    report = svc.report()
    assert report["scan"]["status"] == "SCANNED"
    assert dep(report, "jinja2")["vulnerabilityCount"] == 1


# ported: OsvVulnerabilityScannerTests.configuredLimitsDoNotBorrowCompletionFromAnotherDependency
def test_caps_max_packages(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    report = service(osv, [JINJA, FLASK], tmp_state_dir, vulnerabilities_max_packages=1).scan()
    scan = report["scan"]
    assert (scan["status"], scan["packagesScanned"], scan["packagesSkipped"]) == ("PARTIAL", 1, 1)
    assert scan["message"] == "Scan completed against OSV.dev, but configured package or advisory limits were applied."
    assert [len(json.loads(r.data)["queries"]) for r in osv.opener.requests if r.data] == [1]  # type: ignore[arg-type]
    assert dep(report, "flask")["assessment"] == {
        "queryComplete": False,
        "detailAssessmentComplete": False,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    assert "Some inventory packages were excluded by the scan limit." in report["evidence"]["limitations"]


def test_caps_max_advisories(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-2", "V-1"]}, docs={v: advisory(v, JINJA) for v in ("V-1", "V-2")})
    report = service(osv, [JINJA], tmp_state_dir, vulnerabilities_max_advisories=1).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert [p for p in osv.paths() if p.startswith("/v1/vulns/")] == ["/v1/vulns/V-1"]  # sorted, then capped
    assert dep(report, "jinja2")["assessment"]["detailAssessmentComplete"] is False


def test_whole_scan_deadline_keeps_prior_query_results_and_releases_single_flight(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    packages = [Package(f"package-{index:04}", "1.0", None) for index in range(1001)]
    osv = FakeOsv(ids={"package-0000": ["V-1"]}, docs={"V-1": advisory("V-1", packages[0])})
    calls = 0

    def answer(request: urllib.request.Request) -> Reply:
        nonlocal calls
        if urllib.parse.urlsplit(request.full_url).path != "/v1/querybatch":
            return osv.__call__(request)
        calls += 1
        if calls == 2:
            clock.now = 2.0
        queries = json.loads(request.data)["queries"]  # type: ignore[arg-type]
        return 200, json.dumps(
            {"results": [{"vulns": [{"id": "V-1"}] if q["package"]["name"] == "package-0000" else []} for q in queries]}
        )

    osv.opener.handler = answer
    flight = SingleFlight()
    svc = service(
        osv,
        packages,
        tmp_state_dir,
        flight,
        vulnerabilities_scan_timeout=2.0,
        vulnerabilities_max_packages=1001,
        vulnerabilities_max_advisories=1001,
    )
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    report = svc.scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert "the scan deadline was reached" in report["scan"]["message"]
    assert dep(report, "package-0000")["assessment"]["queryComplete"] is True
    assert flight.active == ""
    assert svc.scan()["scan"]["status"] != "ERROR"


# ported: OsvVulnerabilityScannerTest.degradesToPartialAndRetainsEarlierQuerybatchPagesWhenWholeScanDeadlineExpiresMidBody  # noqa: E501
def test_trickling_body_read_stops_at_deadline_and_releases_single_flight(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    clock = _DeadlineClock()
    response = _TricklingResponse(clock)
    osv = FakeOsv()
    osv.opener = _ResponseOpener(response)  # type: ignore[assignment]
    flight = SingleFlight()
    svc = service(
        osv,
        [JINJA],
        tmp_state_dir,
        flight,
        vulnerabilities_scan_timeout=2.0,
        vulnerabilities_request_timeout=10.0,
    )
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))

    report = svc.scan()

    assert report["scan"]["status"] == "PARTIAL"
    assert "the scan deadline was reached" in report["scan"]["message"]
    assert response.read1_calls == 2
    assert response.read_calls == 0
    assert response.timeouts == [2.0, 1.0]
    assert response.closed is True
    assert flight.active == ""


def test_scan_releases_lock_after_unexpected_opener_exception(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    flight = SingleFlight()
    svc = service(osv, [JINJA], tmp_state_dir, flight)
    osv.opener.handler = lambda _request: RuntimeError("fake opener failure")
    failed = svc.scan()["scan"]
    assert failed["status"] == "ERROR"
    assert failed["message"] == "OSV.dev scan failed because of an unexpected provider error."
    assert flight.active == ""
    osv.opener.handler = osv.__call__
    assert svc.scan()["scan"]["status"] == "SCANNED"
    assert flight.active == ""


def test_scan_releases_lock_after_success_and_allows_another_scan(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    flight = SingleFlight()
    svc = service(osv, [JINJA], tmp_state_dir, flight)
    assert svc.scan()["scan"]["status"] == "SCANNED"
    assert flight.active == ""
    assert svc.scan()["scan"]["status"] == "SCANNED"
    assert flight.active == ""


def test_request_timeouts_never_exceed_request_limit_or_remaining_scan_time(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    osv = FakeOsv(
        ids={JINJA.name: ["V-1"]},
        docs={"V-1": advisory("V-1", JINJA, aliases=("CVE-2024-0001",))},
    )
    original = osv.__call__

    def answer(request: urllib.request.Request) -> Reply:
        reply = original(request)
        clock.now += 0.75
        return reply

    osv.opener.handler = answer
    svc = service(
        osv,
        [JINJA],
        tmp_state_dir,
        vulnerabilities_request_timeout=10.0,
        vulnerabilities_scan_timeout=3.0,
    )
    report = svc.scan()
    assert report["scan"]["status"] == "SCANNED"
    assert all(timeout <= 10.0 for timeout in osv.opener.timeouts)
    assert all(timeout <= remaining for timeout, remaining in zip(osv.opener.timeouts, [3.0, 2.25, 1.5], strict=True))
    assert osv.opener.timeouts == [3.0, 2.25, 1.5]


def test_detail_fetch_deadline_keeps_completed_advisories_and_counts_cancelled_rest(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    svc = service(FakeOsv(), [JINJA], tmp_state_dir)
    deadline = ScanDeadline(2.0, clock)
    monkeypatch.setattr(vuln_service, "ADVISORY_FETCH_CONCURRENCY", 1)

    def fetch(vuln_id: str, scan_deadline: ScanDeadline) -> dict[str, str]:
        scan_deadline.request_budget(1.0)
        if vuln_id == "V-2":
            clock.now = 2.1
        return {"id": vuln_id}

    monkeypatch.setattr(svc._osv, "vuln", fetch)
    docs, withdrawn, failed = svc._fetch(["V-1", "V-2", "V-3"], deadline)  # pyright: ignore[reportPrivateUsage]
    assert docs == {"V-1": {"id": "V-1"}, "V-2": {"id": "V-2"}}
    assert withdrawn == set()
    assert failed == 1
    assert deadline.check_expired() is True


# ported: OsvVulnerabilityScannerTests.degradesToPartialAndRetainsEarlierEpssChunksWhenWholeScanDeadlineExpiresDuringEpss  # noqa: E501
def test_epss_deadline_keeps_earlier_scores_and_marks_only_expired_scan_partial(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    cves = [f"CVE-2024-{index:05}" for index in range(160)]
    ids = [f"V-{index:03}" for index in range(len(cves))]
    docs = {
        vuln_id: {
            "id": vuln_id,
            "aliases": [cve],
            "database_specific": {"severity": "HIGH"},
            "affected": [{"package": {"ecosystem": "PyPI", "name": JINJA.name}, "versions": [JINJA.version]}],
        }
        for vuln_id, cve in zip(ids, cves, strict=True)
    }
    osv = FakeOsv(ids={JINJA.name: ids}, docs=docs)
    original = osv.__call__
    epss_calls = 0

    def answer(request: urllib.request.Request) -> Reply:
        nonlocal epss_calls
        if urllib.parse.urlsplit(request.full_url).path != "/data/v1/epss":
            return original(request)
        epss_calls += 1
        clock.now = 1.5 if epss_calls == 1 else 2.0
        values = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)["cve"][0].split(",")
        return 200, json.dumps({"data": [{"cve": cve, "epss": "0.1", "percentile": "0.2"} for cve in values]})

    osv.opener.handler = answer
    report = service(osv, [JINJA], tmp_state_dir, vulnerabilities_scan_timeout=2.0).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert "enrichment was incomplete or unavailable." in report["scan"]["message"]
    assert any(finding["epssScore"] is not None for finding in dep(report, "jinja2")["vulnerabilities"])
    assert "The vulnerability scan did not complete within its configured limits." in report["evidence"]["limitations"]


class _SteppedClock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def test_epss_deadline_joins_the_other_limitations_in_one_sentence(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    clock = _SteppedClock()
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    doc = {
        "id": "V-1",
        "aliases": ["CVE-2024-00001"],
        "database_specific": {"severity": "HIGH"},
        "affected": [{"package": {"ecosystem": "PyPI", "name": JINJA.name}, "versions": [JINJA.version]}],
    }
    osv = FakeOsv(ids={JINJA.name: ["V-1"]}, docs={"V-1": doc})
    original = osv.__call__

    def answer(request: urllib.request.Request) -> Reply:
        if urllib.parse.urlsplit(request.full_url).path != "/data/v1/epss":
            return original(request)
        clock.now = 3.0
        return 200, json.dumps({"data": []})

    osv.opener.handler = answer
    packages = [JINJA, Package("requests", "2.0.0", None)]
    svc = service(osv, packages, tmp_state_dir, vulnerabilities_scan_timeout=2.0, vulnerabilities_max_packages=1)
    message = svc.scan()["scan"]["message"]
    assert message.startswith(
        "Scan completed against OSV.dev, but configured package or advisory limits were applied; "
        "the scan deadline was reached. EPSS: "
    )


def test_deadline_passing_between_the_provider_and_epss_is_partial(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    clock = _SteppedClock()
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    svc = service(FakeOsv(), [JINJA], tmp_state_dir, vulnerabilities_scan_timeout=2.0)
    provider_scan = svc.provider.scan

    def scan_then_expire(request):
        outcome = provider_scan(request)
        clock.now = 3.0
        return outcome

    monkeypatch.setattr(svc.provider, "scan", scan_then_expire)
    scan = svc.scan()["scan"]
    assert scan["status"] == "PARTIAL"
    assert scan["message"] == "Scan completed against OSV.dev, but the scan deadline was reached."


def test_empty_inventory(tmp_state_dir: Path):
    osv = FakeOsv()
    report = service(osv, [], tmp_state_dir).scan()
    assert (report["scan"]["status"], report["scan"]["message"]) == (
        "SCANNED",
        "No PyPI distributions were discovered to scan.",
    )
    assert osv.opener.requests == []


ONE_UNREADABLE = "1 installed distribution could not be read and is missing from this inventory."
TWO_UNREADABLE = "2 installed distributions could not be read and are missing from this inventory."


# ported: OsvVulnerabilityScannerTests.completedNoMatchEvidenceDoesNotClaimCompleteInventoryCoverage
# new: the scan is PARTIAL and says how many distributions are missing, where BootUI's status stays SCANNED
@pytest.mark.parametrize(("unreadable", "text"), [(1, ONE_UNREADABLE), (2, TWO_UNREADABLE)])
def test_an_unreadable_distribution_makes_a_clean_scan_partial(unreadable: int, text: str, tmp_state_dir: Path):
    report = service(FakeOsv(), InventoryRead([JINJA], unreadable), tmp_state_dir).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"Scan completed against OSV.dev. {text}"
    assert report["evidence"]["coverageComplete"] is False
    assert report["evidence"]["limitations"] == [
        f"Dependency inventory coverage is incomplete: {text.partition(' and ')[0]}."
    ]
    coverage = report["coverage"]
    assert coverage["status"] == "INCOMPLETE"
    assert (coverage["archivesFound"], coverage["archivesIdentified"]) == (1 + unreadable, 1)
    assert coverage["archivesUnidentified"] == unreadable
    assert (coverage["unidentifiedArchives"], coverage["unidentifiedArchivesTruncated"]) == ([], True)


# the genuine case: an inventory read in full stays complete
def test_an_inventory_read_in_full_is_a_complete_scan(tmp_state_dir: Path):
    report = service(FakeOsv(), InventoryRead([JINJA]), tmp_state_dir).scan()
    assert (report["scan"]["status"], report["scan"]["message"]) == ("SCANNED", "Scan completed against OSV.dev.")
    assert (report["coverage"]["status"], report["evidence"]["limitations"]) == ("COMPLETE", [])


# new: nobody knows how many distributions a folder holds that could not be listed, so it is named as a folder
@pytest.mark.parametrize(
    ("unreadable", "folders", "text"),
    [
        (1, 1, "1 folder of the Python path could not be read and is missing from this inventory."),
        (2, 2, "2 folders of the Python path could not be read and are missing from this inventory."),
        (
            3,
            1,
            "2 installed distributions and 1 folder of the Python path could not be read and are missing from this "
            "inventory.",
        ),
    ],
)
def test_a_folder_that_could_not_be_listed_makes_a_clean_scan_partial(
    unreadable: int, folders: int, text: str, tmp_state_dir: Path
):
    svc = service(FakeOsv(), InventoryRead([JINJA], unreadable, folders), tmp_state_dir)
    before, report = svc.report(), svc.scan()
    assert before["scan"]["message"].endswith(f"known vulnerabilities. {text}")
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == f"Scan completed against OSV.dev. {text}"
    assert report["evidence"]["limitations"] == [
        f"Dependency inventory coverage is incomplete: {text.partition(' and are ')[0].partition(' and is ')[0]}."
    ]
    assert report["coverage"]["status"] == "INCOMPLETE"


def test_an_empty_inventory_with_an_unlisted_folder_names_the_folder(tmp_state_dir: Path):
    scan = service(FakeOsv(), InventoryRead([], 1, 1), tmp_state_dir).scan()["scan"]
    assert scan["status"] == "PARTIAL"
    assert "1 folder of the Python path could not be read" in scan["message"]


def test_the_report_before_a_scan_counts_unreadable_distributions(tmp_state_dir: Path):
    svc = service(FakeOsv(), InventoryRead([JINJA], 2), tmp_state_dir)
    for report in (svc.report(), svc.report()):  # the second one uses the inventory kept by the first
        assert report["scan"]["status"] == "NOT_SCANNED"
        assert report["scan"]["message"].endswith(f"known vulnerabilities. {TWO_UNREADABLE}")
        assert report["coverage"]["status"] == "INCOMPLETE"


def test_an_unreadable_distribution_leaves_a_failed_scan_an_error(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch):
    svc = service(FakeOsv(), InventoryRead([JINJA], 1), tmp_state_dir)
    monkeypatch.setattr(svc.provider, "scan", lambda _request: ScanOutcome.error("Scan failed.", 0, []))
    scan = svc.scan()["scan"]
    assert (scan["status"], scan["message"]) == ("ERROR", f"Scan failed. {ONE_UNREADABLE}")


def test_an_inventory_without_a_readable_distribution_is_not_a_finished_scan(tmp_state_dir: Path):
    osv = FakeOsv()
    scan = service(osv, InventoryRead([], 1), tmp_state_dir).scan()["scan"]
    assert (scan["status"], scan["message"]) == (
        "PARTIAL",
        f"No PyPI distributions were discovered to scan. {ONE_UNREADABLE}",
    )
    assert osv.opener.requests == []


def test_dismissed_applied_to_report(tmp_state_dir: Path):
    osv = fixture_osv()
    svc = service(osv, [JINJA, FLASK], tmp_state_dir)
    scanned = svc.scan()
    svc.dismissals.add("GHSA-h75v-3vvj-5mfj::pypi:jinja2")
    report = svc.report()
    jinja = dep(report, "jinja2")
    assert [v["dismissed"] for v in jinja["vulnerabilities"]] == [True]
    assert jinja["vulnerabilities"][0]["triage"] == {
        "state": "DISMISSED",
        "vexState": None,
        "justification": None,
    }
    assert (jinja["vulnerabilityCount"], jinja["highestSeverity"]) == (0, "NONE")
    assert report["vulnerable"] == 0
    assert report["scan"]["vulnerabilitiesFound"] == 0
    assert len(report["severityCounts"]) == 6
    assert all(c["count"] == 0 for c in report["severityCounts"])
    assert report["evidence"] == scanned["evidence"]  # BootUI applyDismissals keeps the evidence

    svc.dismissals.remove("GHSA-h75v-3vvj-5mfj::pypi:jinja2")
    assert svc.report() == scanned


def test_dismissal_matches_package_name_not_other_packages(tmp_state_dir: Path):
    osv = FakeOsv(ids={"jinja2": ["V-1"], "flask": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    osv.docs["V-1"]["affected"].append({"package": {"ecosystem": "PyPI", "name": "flask"}, "versions": ["3.0.0"]})
    svc = service(osv, [JINJA, FLASK], tmp_state_dir)
    svc.scan()
    svc.dismissals.add("V-1::pypi:flask")
    report = svc.report()
    assert dep(report, "flask")["vulnerabilities"][0]["dismissed"] is True
    assert dep(report, "jinja2")["vulnerabilities"][0]["dismissed"] is False


# ported: DependencyReportsTests.clustersDuplicateAliasAdvisoriesPerDependencyWithoutMergingUpstreamOrCrossArtifactFindings  # noqa: E501
def test_active_counts_cluster_raw_aliases_once_at_highest_active_severity(tmp_state_dir: Path):
    ghsa_id = "GHSA-aaaa-bbbb-cccc"
    cve_id = "CVE-2026-1111"
    upstream_id = "OSV-UPSTREAM"
    related_id = "OSV-RELATED"
    ghsa = advisory(ghsa_id, JINJA, "MEDIUM", (cve_id,))
    ghsa["upstream"] = [upstream_id]
    ghsa["related"] = [related_id]
    cve = advisory(cve_id, JINJA, "HIGH")
    cve["affected"].append({"package": {"ecosystem": "PyPI", "name": FLASK.name}, "versions": [FLASK.version]})
    osv = FakeOsv(
        ids={"jinja2": [ghsa_id, cve_id, upstream_id, related_id], "flask": [cve_id]},
        docs={
            ghsa_id: ghsa,
            cve_id: cve,
            upstream_id: advisory(upstream_id, JINJA, "CRITICAL"),
            related_id: advisory(related_id, JINJA, "LOW"),
        },
    )
    svc = service(osv, [JINJA, FLASK], tmp_state_dir)

    report = svc.scan()

    assert dep(report, "jinja2")["vulnerabilityCount"] == 3
    assert dep(report, "flask")["vulnerabilityCount"] == 1
    assert report["scan"]["vulnerabilitiesFound"] == 4
    counts = {item["severity"]: item["count"] for item in report["severityCounts"]}
    assert counts["HIGH"] == 2
    assert counts["MEDIUM"] == 0
    assert counts["CRITICAL"] == 1
    assert counts["LOW"] == 1

    svc.dismissals.add(f"{cve_id}::pypi:jinja2")
    recomputed = svc.report()
    counts = {item["severity"]: item["count"] for item in recomputed["severityCounts"]}
    assert dep(recomputed, "jinja2")["vulnerabilityCount"] == 3
    assert counts["HIGH"] == 1
    assert counts["MEDIUM"] == 1


# ported: OsvVulnerabilityScannerTests.recordsPerDependencyCompletionRatherThanTreatingMissingDetailsAsClean
# (plus the Task 11 ruling: the fetch stage checks the id itself and ports validWithdrawal)
@pytest.mark.parametrize(
    ("outcome", "detail_complete", "kept"),
    [
        ("no-match", True, False),
        ("withdrawn", True, False),
        ("withdrawn-offset", True, False),
        ("missing", False, False),
        ("mismatch", False, False),
        ("malformed", False, False),
        ("timeout", False, False),
        ("body-cap", False, False),
        ("unresolved", False, True),
        ("unknown", True, True),
        ("known", True, True),
        ("malformed-withdrawal", False, True),
        ("non-string-withdrawal", False, True),
        ("blank-withdrawal", False, True),
        ("null-withdrawal", True, True),
    ],
)
def test_per_dependency_completion(tmp_state_dir: Path, outcome: str, detail_complete: bool, kept: bool):
    widget, complete = Package("widget", "1.0.0", None), Package("complete", "1.0.0", None)
    known = advisory("V-RETAINED", widget, "UNSUPPORTED" if outcome == "unknown" else "HIGH")
    detail: Any = {
        "withdrawn": {"id": "V-RETAINED", "withdrawn": "2024-01-01T00:00:00Z"},
        "withdrawn-offset": {"id": "V-RETAINED", "withdrawn": "2024-01-01T00:00:00.123+02:00"},
        "malformed-withdrawal": {"id": "V-RETAINED", "withdrawn": "not-a-timestamp"},
        "non-string-withdrawal": {**known, "withdrawn": 1704067200},
        "blank-withdrawal": {**known, "withdrawn": " "},
        "null-withdrawal": {**known, "withdrawn": None},
        "mismatch": {"id": "OTHER"},
        "malformed": "{bad",
        "timeout": TimeoutError("timed out"),
        "body-cap": " " * (ADVISORY_MAX_BYTES + 1),
        "unresolved": {"id": "V-RETAINED", "affected": {}},
        "missing": None,
    }.get(outcome, known)
    osv = FakeOsv(ids={} if outcome == "no-match" else {"widget": ["V-RETAINED"]}, docs={"V-RETAINED": detail})
    report = service(osv, [complete, widget], tmp_state_dir).scan()
    assert report["scan"]["packagesScanned"] == 2
    expected_ids = ["V-RETAINED"] if outcome in ("missing", "mismatch", "malformed", "timeout", "body-cap") else []
    assert dep(report, "complete")["assessment"] == {
        "queryComplete": True,
        "detailAssessmentComplete": True,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
    widget_dto = dep(report, "widget")
    assert widget_dto["assessment"] == {
        "queryComplete": True,
        "detailAssessmentComplete": detail_complete,
        "unassessedAdvisoryIds": expected_ids,
        "unassessedAdvisoryCount": len(expected_ids),
    }
    assert len(widget_dto["vulnerabilities"]) == (1 if kept else 0)
    if outcome in ("unknown", "malformed-withdrawal"):
        assert widget_dto["vulnerabilities"][0]["severity"] == "UNKNOWN"
    if outcome == "malformed-withdrawal":
        assert report["scan"]["status"] == "PARTIAL"
    fully_assessed = detail_complete and outcome != "unknown"
    assert report["evidence"]["usable"] is True
    assert report["evidence"]["coverageComplete"] is fully_assessed
    assert (report["evidence"]["limitations"] == []) is fully_assessed
    failed_fetch = outcome in ("missing", "mismatch", "malformed", "timeout", "body-cap")
    assert ("1 advisory fetch failed" in report["scan"]["message"]) is failed_fetch


# ported: OsvVulnerabilityScannerTests.fetchesManyDistinctAdvisoriesConcurrentlyWithoutLosingOrMisattributingAny
# ported: OsvVulnerabilityScannerTests.countsConcurrentAdvisoryFetchFailuresCorrectlyAcrossTheBoundedPool
def test_concurrent_fetches_count_failures(tmp_state_dir: Path):
    ids = [f"GHSA-MIX-{i}" for i in range(16)]
    osv = FakeOsv(ids={"widget": ids}, docs={i: advisory(i, Package("widget", "1.0", None)) for i in ids[5:]})
    report = service(osv, [Package("widget", "1.0", None)], tmp_state_dir).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["message"] == "Scan completed against OSV.dev, but 5 advisory fetches failed."
    assert sorted(v["id"] for v in report["dependencies"][0]["vulnerabilities"]) == sorted(ids[5:])


@pytest.mark.parametrize(
    ("withdrawn", "valid"),
    [
        ("2024-01-01T00:00:00Z", True),
        ("2024-01-01T00:00Z", True),
        ("2024-01-01T00:00:00z", True),  # Instant.parse takes a lowercase z
        ("2024-13-01T00:00:00z", False),
        ("2024-01-01T00:00:00.123456789+02:00", True),
        ("2024-01-01 00:00:00Z", False),
        ("20240101T000000Z", False),
        ("2024-01-01T00:00:00+0200", False),
        ("2024-01-01T00:00:00", False),
        ("2024-13-01T00:00:00Z", False),
    ],
)
def test_valid_withdrawal_is_strict_like_instant_parse(withdrawn: str, valid: bool):
    assert _valid_withdrawal({"withdrawn": withdrawn}) is valid


def test_report_before_a_scan_reads_the_inventory_once_and_a_scan_refreshes_it(tmp_state_dir: Path):
    # Task P1: the UI polls report(); the installed distributions do not change without a restart
    calls: list[int] = []

    def inventory() -> list[Package]:
        calls.append(1)
        return [JINJA]

    svc = VulnerabilityService(
        SharpitSettings(),
        OsvClient("http://osv.test", 2.0, FakeOsv().opener),
        EpssClient("http://epss.test", 2.0, FakeOsv().opener),
        inventory,
        DismissalStore(tmp_state_dir),
        SingleFlight(),
    )
    first = svc.report()
    assert svc.report() == first
    assert len(calls) == 1
    svc.scan()
    assert len(calls) == 2  # a scan always re-reads the inventory


# --- lane D4: BootUI 2.2.0 drift -----------------------------------------------------------------------------------

RUNTIME_REACH_UNAVAILABLE = {
    "available": False,
    "unavailableReason": "Code Inventory panel is disabled.",
    "generation": None,
    "note": None,
    "incompleteReason": None,
}


# ported: VulnerabilityReportServiceTests.includesRuntimeReachAndAdvisorySymbolFields
def test_vulnerabilities_new_keys_present(tmp_state_dir: Path):
    report = service(fixture_osv(), [JINJA, FLASK], tmp_state_dir).scan()
    assert report.get("runtimeReach") == RUNTIME_REACH_UNAVAILABLE
    jinja = dep(report, "jinja2")
    assert jinja.get("runtimeReach", "absent") is None
    (ghsa,) = jinja["vulnerabilities"]
    assert ghsa.get("advisorySymbols") == []
    assert ghsa.get("advisorySymbolSource") == "NONE"
    assert ghsa.get("runtimeReach", "absent") is None


def test_vulnerabilities_golden_parity_after_drift(tmp_state_dir: Path):
    from golden import assert_parity

    svc = service(fixture_osv(), [JINJA, FLASK], tmp_state_dir)
    assert_parity("vulnerabilities", "captured", svc.report())
    assert_parity("vulnerabilities", "captured", svc.scan())


def test_osv_down_releases_lock(tmp_state_dir: Path):
    # OSV unreachable (connection refused, not an HTTP status): ERROR, inventory kept, the lock released
    osv = FakeOsv(ids={"jinja2": ["V-1"]}, docs={"V-1": advisory("V-1", JINJA)})
    osv.query = [urllib.error.URLError(ConnectionRefusedError("refused"))]  # type: ignore[list-item]
    flight = SingleFlight()
    svc = service(osv, [JINJA, FLASK], tmp_state_dir, flight)
    failed = svc.scan()
    assert failed["scan"]["status"] == "ERROR"
    assert failed["total"] == 2
    assert svc.scan()["scan"]["status"] == "SCANNED", "the single-flight lock was released"


def test_epss_down_keeps_osv_and_releases_lock(tmp_state_dir: Path):
    osv = fixture_osv()
    osv.epss = urllib.error.URLError(ConnectionRefusedError("refused"))  # type: ignore[assignment]
    svc = service(osv, [JINJA, FLASK], tmp_state_dir)
    report = svc.scan()
    assert report["scan"]["status"] == "SCANNED"
    assert dep(report, "jinja2")["vulnerabilityCount"] == 1
    osv.query = [(200, fixture_text("osv/querybatch.json"))]
    assert svc.scan()["scan"]["status"] == "SCANNED", "the single-flight lock was released"


_MISSING = object()


# ported: DependencyReportsTests.candidatesAreNotFindingsAndSurviveDismissalEpssAndReachCopies
def test_candidates_are_not_findings_and_survive_dismissals_and_epss(tmp_state_dir: Path):
    widget = Package("widget", "1.0", None)
    osv = FakeOsv(ids={"widget": ["MAL-UNFETCHED", "CVE-2026-1234"]}, docs={})
    osv.epss = (200, json.dumps({"data": [{"cve": "CVE-2026-1234", "epss": "0.9", "percentile": "0.99"}]}))
    svc = service(osv, [widget], tmp_state_dir)
    report = svc.scan()

    assert report["vulnerable"] == 0
    assert report["scan"]["vulnerabilitiesFound"] == 0
    assert all(count["count"] == 0 for count in report["severityCounts"])
    assert report["evidence"]["usable"] is False
    assert report["evidence"]["coverageComplete"] is False
    assert osv.paths().count("/data/v1/epss") == 0

    row = dep(report, "widget")
    assert row["vulnerabilities"] == []
    assert row["highestSeverity"] == "NONE"
    assert row["assessment"].get("unassessedAdvisoryIds", _MISSING) == ["MAL-UNFETCHED", "CVE-2026-1234"]
    assert row["assessment"].get("unassessedAdvisoryCount", _MISSING) == 2

    svc.dismissals.add("MAL-UNFETCHED::pypi:widget")
    dismissed = svc.report()
    assert dismissed["evidence"] == report["evidence"]
    assert dep(dismissed, "widget")["vulnerabilities"] == []
    assert dep(dismissed, "widget")["assessment"] == row["assessment"]


# ported: DependencyReportsTests.knownFindingsWithCandidatesKeepPreDismissalUsabilityWithoutCompletionCredit
@pytest.mark.parametrize("severity", ["HIGH", "NONE"])
def test_known_findings_with_candidates_keep_pre_dismissal_usability_without_completion_credit(
    tmp_state_dir: Path, severity: str
):
    widget = Package("widget", "1.0", None)
    osv = FakeOsv(
        ids={"widget": ["V-known", "UNFETCHED"]},
        docs={"V-known": advisory("V-known", widget, severity)},
    )
    svc = service(osv, [widget], tmp_state_dir, vulnerabilities_epss_enabled=False)
    report = svc.scan()

    assert report["evidence"]["usable"] is True
    assert report["evidence"]["coverageComplete"] is False
    row = dep(report, "widget")
    assert row["assessment"].get("unassessedAdvisoryIds", _MISSING) == ["UNFETCHED"]
    assert row["assessment"].get("unassessedAdvisoryCount", _MISSING) == 1

    svc.dismissals.add("V-known::pypi:widget")
    svc.dismissals.add("UNFETCHED::pypi:widget")
    dismissed = svc.report()
    assert dismissed["evidence"] == report["evidence"]
    assert dismissed["vulnerable"] == 0
    assert all(count["count"] == 0 for count in dismissed["severityCounts"])
    assert dep(dismissed, "widget")["assessment"] == row["assessment"]


# ported: OsvVulnerabilityScannerTests.allDetailFailuresRetainDistinctCandidatesWithoutClaimingVulnerabilitiesOrUsability  # noqa: E501
def test_all_detail_failures_retain_distinct_candidates_without_claiming_vulnerabilities_or_usability(
    tmp_state_dir: Path,
):
    widget = Package("widget", "1.0", None)
    osv = FakeOsv()
    osv.query = [
        (
            200,
            json.dumps(
                {"results": [{"vulns": [{"id": "MAL-UNFETCHED"}, {"id": "CVE-2026-1234"}, {"id": "MAL-UNFETCHED"}]}]}
            ),
        )
    ]
    osv.opener.handler = lambda req: (
        (503, "{}") if urllib.parse.urlsplit(req.full_url).path.startswith("/v1/vulns/") else osv(req)
    )
    report = service(osv, [widget], tmp_state_dir, vulnerabilities_epss_enabled=False).scan()

    row = dep(report, "widget")
    assert report["scan"]["status"] == "PARTIAL"
    assert row["assessment"].get("unassessedAdvisoryIds", _MISSING) == ["MAL-UNFETCHED", "CVE-2026-1234"]
    assert row["assessment"].get("unassessedAdvisoryCount", _MISSING) == 2
    assert row["assessment"]["detailAssessmentComplete"] is False
    assert row["vulnerabilities"] == []
    assert row["highestSeverity"] == "NONE"
    assert report["vulnerable"] == 0
    assert report["scan"]["vulnerabilitiesFound"] == 0
    assert all(count["count"] == 0 for count in report["severityCounts"])
    assert report["evidence"]["usable"] is False


# ported: OsvVulnerabilityScannerTests.advisoryCapRetainsBoundedCandidatePreviewAndExactCountWithoutExtraFetches
def test_advisory_cap_retains_bounded_candidate_preview_and_exact_count_without_extra_fetches(tmp_state_dir: Path):
    widget = Package("widget", "1.0", None)
    ids = [f"V-{i}" for i in range(105)]
    osv = FakeOsv(ids={"widget": ids}, docs={"V-0": advisory("V-0", widget, "HIGH")})
    report = service(
        osv,
        [widget],
        tmp_state_dir,
        vulnerabilities_max_advisories=1,
        vulnerabilities_epss_enabled=False,
    ).scan()

    detail_paths = [p for p in osv.paths() if p.startswith("/v1/vulns/")]
    assert len(osv.opener.requests) == 2
    assert detail_paths == ["/v1/vulns/V-0"]
    assert report["scan"]["status"] == "PARTIAL"

    row = dep(report, "widget")
    preview = row["assessment"].get("unassessedAdvisoryIds", _MISSING)
    assert isinstance(preview, list)
    assert len(preview) == 100
    assert "V-0" not in preview
    assert row["assessment"].get("unassessedAdvisoryCount", _MISSING) == 104
    assert row["assessment"]["detailAssessmentComplete"] is False
    assert len(row["vulnerabilities"]) == 1
    assert row["vulnerabilities"][0]["severity"] == "HIGH"
    assert row["highestSeverity"] == "HIGH"
    assert report["scan"]["vulnerabilitiesFound"] == 1


# ported: OsvVulnerabilityScannerTests.degradesToPartialAndRetainsFetchedAdvisoriesWhenWholeScanDeadlineExpiresDuringDetailFetch  # noqa: E501
def test_scan_deadline_cutting_detail_fetches_lists_unfetched_candidates(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    widget = Package("widget", "1.0.0", None)
    osv = FakeOsv(
        ids={"widget": ["V-FAST", "V-SLOW"]},
        docs={"V-FAST": advisory("V-FAST", widget, "HIGH"), "V-SLOW": advisory("V-SLOW", widget, "HIGH")},
    )
    original = osv.__call__

    def answer(request: urllib.request.Request) -> Reply:
        reply = original(request)
        if urllib.parse.urlsplit(request.full_url).path == "/v1/vulns/V-SLOW":
            clock.now = 2.1
        return reply

    osv.opener.handler = answer
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, clock))
    monkeypatch.setattr(vuln_service, "ADVISORY_FETCH_CONCURRENCY", 1)

    report = service(
        osv,
        [widget],
        tmp_state_dir,
        vulnerabilities_scan_timeout=2.0,
        vulnerabilities_epss_enabled=False,
    ).scan()

    assert report["scan"]["status"] == "PARTIAL"
    assert "the scan deadline was reached" in report["scan"]["message"]
    assert "1 advisory fetch failed" in report["scan"]["message"]
    row = dep(report, "widget")
    assert [v["id"] for v in row["vulnerabilities"]] == ["V-FAST"]
    assert row["assessment"].get("unassessedAdvisoryIds", _MISSING) == ["V-SLOW"]
    assert row["assessment"].get("unassessedAdvisoryCount", _MISSING) == 1
    assert row["assessment"].get("detailAssessmentComplete", _MISSING) is False
