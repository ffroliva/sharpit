"""VulnerabilityProvider port and OsvVulnerabilityProvider adapter tests."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.osv import OsvClient
from sharpit.engine.collectors.vulns.osv_provider import OsvVulnerabilityProvider
from sharpit.engine.collectors.vulns.provider import (
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_support import partial_message, run_workers
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.singleflight import SingleFlight
from sharpit.settings import SharpitSettings
from vulns.vulnfakes import FakeOpener, FakeProvider, Reply

PARSER = Package("parser", "1.0.0", None)
OTHER = Package("other", "2.0.0", None)


def _finding(
    vuln_id: str,
    severity: str,
    score: float,
    *,
    aliases: list[str] | None = None,
    references: list[str] | None = None,
    fixed_versions: list[str] | None = None,
    fix_available: bool = False,
    summary: str | None = None,
) -> Finding:
    return Finding(
        id=vuln_id,
        summary=summary,
        details=None,
        severity=severity,
        score=score,
        cvss_version="3.1",
        aliases=aliases or [],
        references=references or [],
        fixed_versions=fixed_versions or [],
        fix_available=fix_available,
    )


def _service(
    provider: VulnerabilityProvider,
    packages: list[Package],
    state_dir: Path,
    **settings: Any,
) -> VulnerabilityService:
    configured = SharpitSettings(vulnerabilities_epss_enabled=False, **settings)
    epss = EpssClient(
        "http://epss.test",
        configured.vulnerabilities_request_timeout,
        FakeOpener(lambda _r: (200, "{}")),
    )
    return VulnerabilityService(
        configured,
        provider,
        epss,
        lambda: list(packages),
        DismissalStore(state_dir),
        SingleFlight(),
    )


# ported: VulnerabilityScanServiceTests.customProviderPopulatesScannerNameNormalizesFindingsAndSkipsEpssByDefault
def test_custom_provider_supplies_scanner_name_and_normalizes_findings(tmp_state_dir: Path) -> None:
    def scan(request: ScanRequest) -> ScanOutcome:
        pkg = request.candidates[0]
        unsorted = [
            _finding("ACME-LOW", "LOW", 3.1, fixed_versions=["1.1.0"], fix_available=True, summary="Low issue"),
            _finding(
                "CVE-2026-1111",
                "CRITICAL",
                9.8,
                aliases=["GHSA-xxxx-yyyy-zzzz"],
                references=["https://sca.acme.internal/CVE-2026-1111"],
                fixed_versions=["1.2.0"],
                fix_available=True,
                summary="Critical issue",
            ),
            _finding(
                "GHSA-xxxx-yyyy-zzzz",
                "HIGH",
                8.0,
                aliases=["CVE-2026-1111"],
                summary="Duplicate alias advisory",
            ),
        ]
        enriched = ScannedDependency(pkg, unsorted, query_complete=True, detail_complete=True)
        return ScanOutcome.scanned(
            "Scan completed against Acme SCA.",
            1,
            [enriched],
            {
                "CVE-2026-1111": frozenset({"GHSA-xxxx-yyyy-zzzz"}),
                "GHSA-xxxx-yyyy-zzzz": frozenset({"CVE-2026-1111"}),
            },
        )

    provider = FakeProvider(handler=scan)
    svc = _service(provider, [PARSER], tmp_state_dir)

    unscanned = svc.report()
    assert unscanned["scan"]["scanner"] == "Acme SCA"
    assert unscanned["scan"]["status"] == "NOT_SCANNED"
    assert "Click Scan with Acme SCA" in unscanned["scan"]["message"]

    scanned = svc.scan()
    assert scanned["scan"]["scanner"] == "Acme SCA"
    assert scanned["scan"]["status"] == "SCANNED"
    assert scanned["scan"]["packagesScanned"] == 1
    assert scanned["scan"]["vulnerabilitiesFound"] == 2
    dep = scanned["dependencies"][0]
    assert dep["highestSeverity"] == "CRITICAL"
    assert dep["vulnerabilityCount"] == 2
    assert [v["id"] for v in dep["vulnerabilities"]] == ["CVE-2026-1111", "GHSA-xxxx-yyyy-zzzz", "ACME-LOW"]


# ported: VulnerabilityScanServiceTests.disabledProviderAndRuntimeExceptionsFailClosedWithoutLeakingCredentials
# Disabled-provider half; tests/fastapi/test_vulns_api.py ports the runtime-exception half over every surface.
def test_custom_provider_disabled_refuses_scan_with_provider_message(tmp_state_dir: Path) -> None:
    provider = FakeProvider(
        provider_id="nexus-iq",
        display_name="Sonatype Nexus IQ",
        enabled=False,
        disabled_message="Sonatype Nexus IQ scanning requires configuration.",
    )
    svc = _service(provider, [PARSER], tmp_state_dir)

    unscanned = svc.report()
    assert unscanned["scanningEnabled"] is False
    assert unscanned["scan"]["scanner"] == "Sonatype Nexus IQ"
    assert unscanned["scan"]["status"] == "NOT_SCANNED"
    assert unscanned["scan"]["message"] == "Sonatype Nexus IQ scanning requires configuration."

    refused = svc.scan()
    assert refused["scanningEnabled"] is False
    assert refused["scan"]["scanner"] == "Sonatype Nexus IQ"
    assert refused["scan"]["status"] == "DISABLED"
    assert refused["scan"]["message"] == "Sonatype Nexus IQ scanning requires configuration."
    assert provider.requests == []


def test_custom_provider_raw_aliases_none_falls_back_to_finding_aliases(tmp_state_dir: Path) -> None:
    def scan(request: ScanRequest) -> ScanOutcome:
        pkg = request.candidates[0]
        findings = [
            _finding("CVE-2026-2222", "CRITICAL", 9.8, aliases=["GHSA-aaaa-bbbb-cccc"]),
            _finding("GHSA-aaaa-bbbb-cccc", "HIGH", 7.5, aliases=["CVE-2026-2222"]),
        ]
        return ScanOutcome.scanned(
            "Scan completed against Acme SCA.",
            1,
            [ScannedDependency(pkg, findings, query_complete=True, detail_complete=True)],
            raw_aliases=None,
        )

    svc = _service(FakeProvider(handler=scan), [PARSER], tmp_state_dir)
    report = svc.scan()
    dep = report["dependencies"][0]
    assert dep["vulnerabilityCount"] == 1
    assert report["scan"]["vulnerabilitiesFound"] == 1
    counts = {item["severity"]: item["count"] for item in report["severityCounts"]}
    assert counts["CRITICAL"] == 1
    assert counts["HIGH"] == 0


def test_custom_provider_capped_candidates_marks_scanned_outcome_partial(tmp_state_dir: Path) -> None:
    provider = FakeProvider()
    svc = _service(provider, [PARSER, OTHER], tmp_state_dir, vulnerabilities_max_packages=1)

    report = svc.scan()
    assert len(provider.requests) == 1
    assert provider.requests[0].candidates == (PARSER,)
    assert provider.requests[0].dependencies == (PARSER, OTHER)
    assert report["scan"]["status"] == "PARTIAL"
    assert report["scan"]["packagesScanned"] == 1
    assert report["scan"]["packagesSkipped"] == 1


def test_provider_modules_open_no_transport(no_side_effects: Any, tmp_state_dir: Path) -> None:
    import importlib.util
    import sys

    import sharpit.engine.collectors.vulns.osv_provider as osv_provider_mod
    import sharpit.engine.collectors.vulns.provider as provider_mod
    from sharpit.engine.collectors.vulns.osv import OsvClient

    for probe_name, source_file in (
        ("_probe_vuln_provider", provider_mod.__file__),
        ("_probe_vuln_osv_provider", osv_provider_mod.__file__),
    ):
        assert source_file is not None
        spec = importlib.util.spec_from_file_location(probe_name, source_file)
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[probe_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(probe_name, None)

    provider = osv_provider_mod.OsvVulnerabilityProvider(OsvClient("http://osv.test", 2.0))
    configured = SharpitSettings()
    svc = VulnerabilityService(
        configured,
        provider,
        EpssClient("http://epss.test", configured.vulnerabilities_request_timeout),
        lambda: [PARSER],
        DismissalStore(tmp_state_dir),
        SingleFlight(),
    )
    report = svc.report()
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert report["scan"]["scanner"] == "OSV.dev"
    assert no_side_effects.violations == []


def test_custom_provider_blank_display_name_defaults_to_osv_scanner_name(tmp_state_dir: Path) -> None:
    svc = _service(FakeProvider(display_name="   "), [PARSER], tmp_state_dir)
    assert svc.report()["scan"]["scanner"] == "OSV.dev"
    assert svc.scan()["scan"]["scanner"] == "OSV.dev"


def test_osv_provider_properties_and_request_outcome_defaults() -> None:
    from sharpit.engine.collectors.vulns.osv import OsvClient
    from sharpit.engine.collectors.vulns.osv_provider import OsvVulnerabilityProvider

    provider = OsvVulnerabilityProvider(OsvClient("http://osv.test", 2.0))
    assert provider.id == "osv"
    assert provider.display_name == "OSV.dev"
    assert provider.enabled is True
    assert provider.public_network_default is True
    assert "SHARPIT_VULNERABILITIES_OSV_ENABLED=true" in provider.disabled_message

    request = ScanRequest(
        dependencies=[PARSER],
        candidates=[PARSER],
        request_timeout=0.0,
        scan_timeout=-5.0,
        max_packages=0,
        max_advisories=-1,
    )
    assert request.request_timeout == 10.0
    assert request.scan_timeout == 60.0
    assert request.max_packages == 1
    assert request.max_advisories == 1

    outcome = ScanOutcome("  ", "  done  ", -3, [], {"": frozenset({"X"}), "CVE-1": frozenset({"GHSA-1"})})
    assert outcome.status == "ERROR"
    assert outcome.message == "done"
    assert outcome.packages_scanned == 0
    assert outcome.raw_aliases == {"CVE-1": frozenset({"GHSA-1"})}


def test_tools_vulnerability_service_wires_osv_provider(no_side_effects: Any, tmp_state_dir: Path) -> None:
    from sharpit.engine.activation import ActivationStatus
    from sharpit.engine.collectors.vulns.osv_provider import OsvVulnerabilityProvider
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.tools import vulnerability_service

    class _StubIntrospector:
        framework = "fastapi"
        framework_version = "0.0"

        def routes(self) -> list[Any]:
            return []

        def dependencies(self) -> list[Any]:
            return []

        def app_name(self) -> str:
            return "stub"

        def app_version(self) -> str:
            return "0.0"

    ctx = SharpitContext(
        SharpitSettings(state_dir=str(tmp_state_dir)),
        ActivationStatus(True, "ON", "test", ()),
        _StubIntrospector(),  # type: ignore[arg-type]
    )
    svc = vulnerability_service(ctx)
    assert isinstance(svc.provider, OsvVulnerabilityProvider)
    assert svc.report()["scan"]["scanner"] == "OSV.dev"
    assert no_side_effects.violations == []


# --- shared provider parts -------------------------------------------------------------------------------------------


def test_no_fetch_thread_outlives_a_scan_that_hit_its_deadline(tmp_state_dir: Path) -> None:
    fetchers: list[threading.Thread] = []
    never = threading.Event()

    def answer(request: urllib.request.Request) -> Reply:
        if request.full_url.endswith("querybatch"):
            return 200, json.dumps({"results": [{"vulns": [{"id": f"V-{n}"} for n in range(3)]}]})
        fetchers.append(threading.current_thread())
        never.wait(0.8)  # ends by itself, after the deadline
        return 200, "{}"

    provider = OsvVulnerabilityProvider(OsvClient("http://osv.test", 5.0, FakeOpener(answer)))
    scan = _service(provider, [PARSER], tmp_state_dir, vulnerabilities_scan_timeout=0.2).scan()["scan"]
    alive = [thread for thread in fetchers if thread.is_alive()]
    assert fetchers  # on a busy machine not each of the three has started when the deadline passes
    assert alive == []
    assert scan["status"] == "PARTIAL"
    assert scan["message"] == (
        "Scan completed against OSV.dev, but the scan deadline was reached; 3 advisory fetches failed."
    )


def test_run_workers_without_calls_returns_an_empty_list() -> None:
    assert run_workers([], 4, ScanDeadline(5.0)) == []


def test_run_workers_keeps_the_order_and_gives_none_for_a_failed_call() -> None:
    first_may_end = threading.Event()

    def first() -> str:
        return "first" if first_may_end.wait(5) else "the second call never ran"

    def second() -> str:
        first_may_end.set()
        raise OSError

    assert run_workers([first, second, lambda: "third"], 2, ScanDeadline(10.0)) == ["first", None, "third"]


@pytest.mark.parametrize("workers", [0, 1])
def test_run_workers_starts_no_call_after_the_deadline(workers: int) -> None:
    now = [0.0]
    deadline = ScanDeadline(1.0, lambda: now[0])  # type: ignore[arg-type]
    started: list[str] = []

    def call(name: str) -> str:
        started.append(name)
        now[0] = 1.0
        return name

    results = run_workers([lambda: call("a"), lambda: call("b")], workers, deadline)
    assert started == ["a"]
    assert results == ["a", None]


def test_run_workers_uses_no_more_threads_than_asked() -> None:
    threads: set[int] = set()

    def call() -> None:
        threads.add(threading.get_ident())
        threading.Event().wait(0.02)

    run_workers([call] * 8, 2, ScanDeadline(10.0))
    assert len(threads) == 2


def test_partial_message_joins_the_reasons() -> None:
    assert partial_message("Acme SCA", []) == "Scan completed against Acme SCA."
    assert partial_message("Acme SCA", ["a", "b"]) == "Scan completed against Acme SCA, but a; b."
