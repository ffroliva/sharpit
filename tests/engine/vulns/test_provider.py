"""VulnerabilityProvider port and OsvVulnerabilityProvider adapter tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from vulnfakes import FakeOpener

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider import (
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.singleflight import SingleFlight
from sharpit.settings import SharpitSettings

PARSER = Package("parser", "1.0.0", None)
OTHER = Package("other", "2.0.0", None)


class FakeProvider:
    def __init__(
        self,
        *,
        provider_id: str = "acme-sca",
        display_name: str = "Acme SCA",
        enabled: bool = True,
        disabled_message: str = "Acme SCA scanning is disabled.",
        public_network_default: bool = False,
        handler: Callable[[ScanRequest], ScanOutcome] | None = None,
    ) -> None:
        self._id = provider_id
        self._display_name = display_name
        self._enabled = enabled
        self._disabled_message = disabled_message
        self._public_network_default = public_network_default
        self._handler = handler
        self.requests: list[ScanRequest] = []

    @property
    def id(self) -> str:
        return self._id

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def disabled_message(self) -> str:
        return self._disabled_message

    @property
    def public_network_default(self) -> bool:
        return self._public_network_default

    def scan(self, request: ScanRequest) -> ScanOutcome:
        self.requests.append(request)
        if self._handler is not None:
            return self._handler(request)
        return ScanOutcome.scanned(
            f"Scan completed against {self._display_name}.",
            len(request.candidates),
            [ScannedDependency(pkg, [], query_complete=True, detail_complete=True) for pkg in request.dependencies],
            {},
        )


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
# Disabled-provider half only; the runtime-exception half of that test is not ported here.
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
