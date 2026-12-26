"""Provider selection from the settings (BootUI ``VulnerabilityProviders`` and ``SpringVulnerabilityProviders``),
its fail-closed refusals, and the EPSS override of ``VulnerabilityScanService``.

The selection cases start from ``SHARPIT_*`` values and end at the per-install service, so they cover the whole path
from a setting to a request.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import sharpit.engine.collectors.vulns.service as vuln_service
import sharpit.engine.tools as tools
from conftest import SideEffectGuard
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.epss import EpssClient, EpssResult
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.osv import OsvClient, QueryResult
from sharpit.engine.collectors.vulns.provider import ScannedDependency, ScanOutcome, ScanRequest
from sharpit.engine.collectors.vulns.provider_support import ProviderSpec
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.context import SharpitContext
from sharpit.engine.singleflight import SingleFlight
from sharpit.settings import SharpitSettings, load_settings
from vulns.vulnfakes import FakeOpener, FakeProvider

LIB = Package("lib", "1.0.0", None)
OTHER = Package("other", "2.0.0", None)
PROVIDER = "SHARPIT_VULNERABILITIES_PROVIDER"
ENABLED = "SHARPIT_VULNERABILITIES_ENABLED"
OSV_ENABLED = "SHARPIT_VULNERABILITIES_OSV_ENABLED"
EPSS_ENABLED = "SHARPIT_VULNERABILITIES_EPSS_ENABLED"
OSV_BASE_URI = "SHARPIT_VULNERABILITIES_OSV_BASE_URI"
EPSS_BASE_URI = "SHARPIT_VULNERABILITIES_EPSS_BASE_URI"
UNAVAILABLE = [
    ("snyk", "Snyk"),
]


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The OSV and EPSS calls made; each client method answers without a socket."""
    calls: list[str] = []

    def querybatch(_self: OsvClient, packages: list[Package], _deadline: ScanDeadline) -> QueryResult:
        calls.append("osv")
        return QueryResult(ids={}, complete=set(packages), failed=[], truncated=False)

    def scores(_self: EpssClient, _cves: list[str], _deadline: ScanDeadline) -> EpssResult:
        calls.append("epss")
        return EpssResult({}, False)

    monkeypatch.setattr(OsvClient, "querybatch", querybatch)
    monkeypatch.setattr(EpssClient, "scores", scores)
    monkeypatch.setattr(tools, "inventory", lambda: [LIB])
    return calls


def _installed(state_dir: Path, environ: dict[str, str], **kwargs: Any) -> VulnerabilityService:
    settings = load_settings({"state_dir": str(state_dir), **kwargs}, environ)
    introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
    return tools.vulnerability_service(SharpitContext(settings, ActivationStatus(True, "ON", "test", ()), introspector))


@pytest.mark.parametrize("raw", ["", "  ", " OSV ", "osv.dev", " Osv.Dev "])
def test_osv_aliases_select_osv(raw: str, requests: list[str], tmp_state_dir: Path) -> None:
    svc = _installed(tmp_state_dir, {PROVIDER: raw})
    scan = svc.scan()["scan"]
    assert svc.provider.id == "osv"
    assert scan["status"] == "SCANNED"
    assert requests == ["osv"]


@pytest.mark.parametrize(("raw", "name"), [*UNAVAILABLE, (" Snyk ", "Snyk")])
def test_recognized_but_unavailable_provider_is_disabled(
    raw: str, name: str, requests: list[str], tmp_state_dir: Path
) -> None:
    svc = _installed(tmp_state_dir, {PROVIDER: raw})
    unscanned = svc.report()
    assert unscanned["scanningEnabled"] is False
    assert unscanned["scan"]["scanner"] == name
    refused = svc.scan()["scan"]
    assert svc.provider.id == raw.strip().lower()
    assert refused["status"] == "DISABLED"
    assert refused["message"].startswith(f"{name} scanning is not available in this version of sharpit.")


@pytest.mark.parametrize(
    "raw", [*(row[0] for row in UNAVAILABLE), "dependency-track", "nexus-iq", "acme", "osv,snyk", "https://osv.dev"]
)
def test_unimplemented_provider_never_reaches_osv(
    raw: str, requests: list[str], no_side_effects: SideEffectGuard, tmp_state_dir: Path
) -> None:
    svc = _installed(tmp_state_dir, {PROVIDER: raw, EPSS_ENABLED: "true"})
    svc.report()
    svc.scan()
    assert requests == []
    assert no_side_effects.violations == []


def test_unknown_provider_is_disabled_and_named(requests: list[str], tmp_state_dir: Path) -> None:
    svc = _installed(tmp_state_dir, {PROVIDER: " ac\x00me\x1b[31m\x85 "})
    refused = svc.scan()
    assert svc.provider.id == "unknown"
    assert refused["scanningEnabled"] is False
    assert refused["scan"]["scanner"] == "Unconfigured scanner"
    assert refused["scan"]["status"] == "DISABLED"
    assert refused["scan"]["message"] == (
        "Unknown SHARPIT_VULNERABILITIES_PROVIDER 'acme[31m'. Supported providers: osv, nexus-iq, dependency-track."
    )


def test_the_provider_table_drives_selection_and_the_supported_list(
    requests: list[str], tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = ProviderSpec("acme", "Acme SCA", ("acme.io",), lambda _settings: FakeProvider())
    planned = ProviderSpec("planned", "Planned SCA")
    monkeypatch.setattr(vuln_service, "PROVIDERS", (*vuln_service.PROVIDERS, acme, planned))
    unknown = _installed(tmp_state_dir, {PROVIDER: "other"}).scan()["scan"]
    assert unknown["message"] == (
        "Unknown SHARPIT_VULNERABILITIES_PROVIDER 'other'. Supported providers: osv, nexus-iq, dependency-track, acme."
    )
    by_alias = _installed(tmp_state_dir, {PROVIDER: " Acme.IO "})
    assert by_alias.provider.id == "acme-sca"
    unavailable = _installed(tmp_state_dir, {PROVIDER: "planned"}).scan()["scan"]
    assert unavailable["scanner"] == "Planned SCA"
    assert unavailable["message"] == (
        "Planned SCA scanning is not available in this version of sharpit. "
        "Set SHARPIT_VULNERABILITIES_PROVIDER=osv to scan with OSV.dev."
    )


def test_unknown_provider_value_is_cut_at_64_characters(requests: list[str], tmp_state_dir: Path) -> None:
    message = _installed(tmp_state_dir, {PROVIDER: "x" * 200}).scan()["scan"]["message"]
    assert f"'{'x' * 64}...'" in message


@pytest.mark.parametrize("pad", ["", "x" * 40])
def test_unknown_provider_value_is_masked_before_it_is_cut(pad: str, requests: list[str], tmp_state_dir: Path) -> None:
    raw = f"https://{pad}admin:super-secret-canary-value@sca.internal"
    message = _installed(tmp_state_dir, {PROVIDER: raw}).scan()["scan"]["message"]
    assert message.startswith("Unknown SHARPIT_VULNERABILITIES_PROVIDER")
    assert "super-secret" not in message


@pytest.mark.parametrize("key", ["correct horse battery staple plum pie", "plum pie " * 12 + "end"])
def test_unknown_provider_value_never_shows_the_identity_key(
    key: str, requests: list[str], tmp_state_dir: Path
) -> None:
    svc = _installed(tmp_state_dir, {PROVIDER: key, "SHARPIT_IDENTITY_KEY": key})
    message = svc.scan()["scan"]["message"]
    assert "plum" not in message
    assert message == (
        "Unknown SHARPIT_VULNERABILITIES_PROVIDER '******'. Supported providers: osv, nexus-iq, dependency-track."
    )


@pytest.mark.parametrize("raw", ["osv.internal:8080", "https://user:pass@osv.internal", "https://osv.internal?key=1"])
def test_invalid_osv_base_uri_disables_osv(
    raw: str, requests: list[str], no_side_effects: SideEffectGuard, tmp_state_dir: Path
) -> None:
    svc = _installed(tmp_state_dir, {OSV_BASE_URI: raw})
    unscanned = svc.report()
    refused = svc.scan()
    assert requests == []
    reason = "OSV scanning is disabled because SHARPIT_VULNERABILITIES_OSV_BASE_URI is invalid."
    assert unscanned["scanningEnabled"] is False
    assert unscanned["scan"]["message"] == reason
    assert refused["scanningEnabled"] is False
    assert refused["scan"]["status"] == "DISABLED"
    assert refused["scan"]["scanner"] == "OSV.dev"
    assert refused["scan"]["message"] == reason
    assert no_side_effects.violations == []


def test_invalid_epss_base_uri_skips_enrichment(
    requests: list[str], tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "select_provider", lambda *_args: _with_cve())
    svc = _installed(tmp_state_dir, {EPSS_BASE_URI: "epss.internal:8080", EPSS_ENABLED: "true"})
    assert svc.report()["scan"]["status"] == "NOT_SCANNED"
    scan = svc.scan()["scan"]
    assert requests == []
    assert scan["status"] == "SCANNED"
    assert scan["message"] == (
        "Scan completed. EPSS: enrichment skipped because SHARPIT_VULNERABILITIES_EPSS_BASE_URI is invalid."
    )


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        (
            {ENABLED: "false"},
            "OSV.dev scanning is disabled. Set SHARPIT_VULNERABILITIES_ENABLED=true to allow on-demand scans.",
        ),
        (
            {OSV_ENABLED: "false"},
            "OSV scanning is disabled. Set SHARPIT_VULNERABILITIES_OSV_ENABLED=true to allow on-demand scans.",
        ),
    ],
)
def test_report_says_why_scanning_is_disabled(
    environ: dict[str, str], message: str, requests: list[str], tmp_state_dir: Path
) -> None:
    report = _installed(tmp_state_dir, environ).report()
    assert report["scanningEnabled"] is False
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert report["scan"]["message"] == message


def test_non_text_provider_does_not_fall_back_to_osv(requests: list[str], tmp_state_dir: Path) -> None:
    assert hasattr(SharpitSettings(), "vulnerabilities_provider")
    svc = _installed(tmp_state_dir, {}, vulnerabilities_provider=["osv"])
    assert svc.scan()["scan"]["status"] == "DISABLED"
    assert requests == []


@pytest.mark.parametrize("value", ["false", "maybe"])
@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("osv", "OSV.dev"),
        ("dependency-track", "OWASP Dependency-Track"),
        *UNAVAILABLE,
        ("acme", "Unconfigured scanner"),
    ],
)
def test_disabled_scanning_wins_over_every_provider(
    raw: str, name: str, value: str, requests: list[str], tmp_state_dir: Path
) -> None:
    refused = _installed(tmp_state_dir, {PROVIDER: raw, ENABLED: value}).scan()
    assert refused["scanningEnabled"] is False
    assert refused["scan"]["status"] == "DISABLED"
    assert refused["scan"]["message"] == (
        f"{name} scanning is disabled. Set SHARPIT_VULNERABILITIES_ENABLED=true to allow on-demand scans."
    )
    assert requests == []


def test_osv_switch_disables_osv(requests: list[str], tmp_state_dir: Path) -> None:
    refused = _installed(tmp_state_dir, {OSV_ENABLED: "false"}).scan()["scan"]
    assert refused["status"] == "DISABLED"
    assert refused["message"] == (
        "OSV scanning is disabled. Set SHARPIT_VULNERABILITIES_OSV_ENABLED=true to allow on-demand scans."
    )
    assert requests == []


def test_osv_switch_leaves_other_providers_alone(requests: list[str], tmp_state_dir: Path) -> None:
    svc = _service(FakeProvider(), tmp_state_dir, vulnerabilities_osv_enabled=False)
    assert svc.report()["scanningEnabled"] is True
    assert svc.scan()["scan"]["status"] == "SCANNED"


# --- EPSS override and the shared post-processing --------------------------------------------------------------------


def _service(
    provider: Any, state_dir: Path, opener: FakeOpener | None = None, packages: tuple[Package, ...] = (LIB,), **kw: Any
) -> VulnerabilityService:
    settings = SharpitSettings(**kw)
    epss = EpssClient("http://epss.test", 2.0, opener or _epss())
    return VulnerabilityService(
        settings, provider, epss, lambda: list(packages), DismissalStore(state_dir), SingleFlight()
    )


def _epss() -> FakeOpener:
    row = {"cve": "CVE-2026-2222", "epss": "0.42", "percentile": "0.91"}
    return FakeOpener(lambda _request: (200, json.dumps({"data": [row]})))


def _with_cve(status: str = "SCANNED", message: str = "Scan completed.") -> FakeProvider:
    def scan(request: ScanRequest) -> ScanOutcome:
        finding = Finding(
            id="CVE-2026-2222",
            summary="Issue",
            details=None,
            severity="HIGH",
            score=7.5,
            cvss_version="3.1",
            aliases=[],
            references=[],
            fixed_versions=[],
            fix_available=False,
        )
        found = ScannedDependency(request.candidates[0], [finding], query_complete=True, detail_complete=True)
        return ScanOutcome(status, message, 1, [found])

    return FakeProvider(provider_id="enterprise", display_name="Enterprise SCA", handler=scan)


# ported: VulnerabilityScanServiceTests.nonOsvProviderEnrichesWithEpssOnlyWhenExplicitlyEnabled
def test_non_osv_provider_enriches_with_epss_when_enabled(tmp_state_dir: Path) -> None:
    opener = _epss()
    report = _service(_with_cve(), tmp_state_dir, opener, vulnerabilities_epss_enabled=True).scan()
    assert len(opener.requests) == 1
    assert report["dependencies"][0]["vulnerabilities"][0]["epssScore"] == 0.42


# ported: VulnerabilityScanServiceTests.customProviderPopulatesScannerNameNormalizesFindingsAndSkipsEpssByDefault
def test_non_osv_provider_sends_no_cve_to_epss_by_default(tmp_state_dir: Path) -> None:
    opener = _epss()
    report = _service(_with_cve(), tmp_state_dir, opener).scan()
    assert report["scan"]["status"] == "SCANNED"
    assert opener.requests == []


@pytest.mark.parametrize(("override", "calls"), [(None, 1), (True, 1), (False, 0)])
def test_unset_epss_follows_the_public_network_default(override: bool | None, calls: int, tmp_state_dir: Path) -> None:
    provider = _with_cve()
    provider._public_network_default = True  # pyright: ignore[reportPrivateUsage]
    opener = _epss()
    _service(provider, tmp_state_dir, opener, vulnerabilities_epss_enabled=override).scan()
    assert len(opener.requests) == calls


def test_epss_setting_is_unset_by_default() -> None:
    assert load_settings({}, {EPSS_ENABLED: ""}).vulnerabilities_epss_enabled is None


@pytest.mark.parametrize("source", ["env", "kwarg"])
def test_invalid_epss_setting_is_off_with_a_warning(source: str) -> None:
    kwargs, environ = (
        ({}, {EPSS_ENABLED: "maybe"}) if source == "env" else ({"vulnerabilities_epss_enabled": "maybe"}, {})
    )
    settings = load_settings(kwargs, environ)
    assert settings.vulnerabilities_epss_enabled is False
    assert f"Ignoring invalid {EPSS_ENABLED} value 'maybe'" in settings.warnings


# ported: OsvVulnerabilityScannerTests.degradesToPartialAndRetainsEarlierEpssChunksWhenWholeScanDeadlineExpiresDuringEpss  # noqa: E501
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Scan completed against Enterprise SCA.",
            "Scan completed against Enterprise SCA, but the scan deadline was reached. EPSS: ",
        ),
        ("Two applications were read.", "Two applications were read. The scan deadline was reached. EPSS: "),
    ],
)
def test_epss_deadline_makes_a_provider_scan_partial(
    message: str, expected: str, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(vuln_service, "ScanDeadline", lambda timeout: ScanDeadline(timeout, lambda: now[0]))

    def expire(_request: Any) -> tuple[int, str]:
        now[0] = 3.0
        return 200, '{"data": []}'

    svc = _service(
        _with_cve(message=message),
        tmp_state_dir,
        FakeOpener(expire),
        vulnerabilities_epss_enabled=True,
        vulnerabilities_scan_timeout=2.0,
    )
    scan = svc.scan()["scan"]
    assert scan["status"] == "PARTIAL"
    assert scan["message"].startswith(expected)


def test_skipped_packages_make_an_enriched_scan_partial(tmp_state_dir: Path) -> None:
    svc = _service(
        _with_cve(),
        tmp_state_dir,
        packages=(LIB, OTHER),
        vulnerabilities_epss_enabled=True,
        vulnerabilities_max_packages=1,
    )
    scan = svc.scan()["scan"]
    assert scan["status"] == "PARTIAL"
    assert scan["packagesSkipped"] == 1


def test_failed_scan_skips_epss(tmp_state_dir: Path) -> None:
    opener = _epss()
    provider = _with_cve(status="ERROR", message="Enterprise SCA refused the request.")
    svc = _service(
        provider, tmp_state_dir, opener, (LIB, OTHER), vulnerabilities_epss_enabled=True, vulnerabilities_max_packages=1
    )
    scan = svc.scan()["scan"]
    assert scan["status"] == "ERROR"
    assert scan["message"] == "Enterprise SCA refused the request."
    assert opener.requests == []
