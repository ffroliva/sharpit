"""Vulnerability scan service (port of BootUI ``VulnerabilityScanService``, ``VulnerabilitiesController``,
``SpringVulnerabilityProviders``, and ``DependencyReports`` ``report``, ``evidence``, ordering, and
``applyDismissals``).

``report()`` never touches the network: it renders the cached scan, or the bare inventory as ``NOT_SCANNED``. ``scan()``
is the only path to the vulnerability provider and EPSS; it runs under the single-flight lock and caches its result
itself, so a scan whose caller stopped waiting (a ToolGate timeout) still lands in the cache. Dismissals and VEX
decisions are re-read and applied on every render; the cache itself is never mutated by them.

PyPI adaptations: ``groupId`` is ``"pypi"``, ``artifactId``/``packageName`` the PEP 503 name, ``source``
``"importlib.metadata"``, and the Maven-worded messages are reworded. A distribution without a readable name or version
counts as BootUI's unidentified archive: coverage is ``INCOMPLETE``, and a scan is then ``PARTIAL`` for every provider.
Dropped: BootUI's ``" <query failure>."`` message suffix, because ``OsvClient.querybatch`` reports failed packages
without the failure text.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from typing import Any, Final

from sharpit.engine.advisors.dismissals import DismissalStore, rule_id
from sharpit.engine.advisors.report import evidence, severity_counts
from sharpit.engine.collectors.vulns.assessment import assessment as make_assessment
from sharpit.engine.collectors.vulns.cvss import SEVERITIES
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.dependency_track import (
    DEPENDENCY_TRACK_ID,
    DISPLAY_NAME,
    create_dependency_track,
)
from sharpit.engine.collectors.vulns.epss import EpssClient, canonical_cve_id
from sharpit.engine.collectors.vulns.interpreter import Finding, compare_versions
from sharpit.engine.collectors.vulns.inventory import InventoryRead, Package
from sharpit.engine.collectors.vulns.nexus_iq import NEXUS_IQ_ID, NEXUS_IQ_NAME, create_nexus_iq
from sharpit.engine.collectors.vulns.osv import OsvClient
from sharpit.engine.collectors.vulns.osv_provider import (
    ADVISORY_FETCH_CONCURRENCY as ADVISORY_FETCH_CONCURRENCY,
)
from sharpit.engine.collectors.vulns.osv_provider import (
    DISABLED_MESSAGE as DISABLED_MESSAGE,
)
from sharpit.engine.collectors.vulns.osv_provider import (
    OsvVulnerabilityProvider,
    valid_withdrawal,
)
from sharpit.engine.collectors.vulns.provider import (
    DEFAULT_SCANNER,
    OSV_ID,
    DisabledProvider,
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
    unknown_provider,
)
from sharpit.engine.collectors.vulns.provider_support import ProviderSpec, partial_message
from sharpit.engine.collectors.vulns.snyk import SNYK_ID, SNYK_NAME, create_snyk
from sharpit.engine.collectors.vulns.vex import CycloneDxVexFile, VexError, VulnerabilityTriage
from sharpit.engine.masking import Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.settings import PanelSettings, SharpitSettings

_LOG = logging.getLogger("sharpit")
OPERATION = "vulnerabilities-scan"
EMPTY_MESSAGE = "No PyPI distributions were discovered to scan."
_SOURCE = "importlib.metadata"
_valid_withdrawal = valid_withdrawal


def _osv(settings: SharpitSettings) -> VulnerabilityProvider:
    base_uri = settings.vulnerabilities_osv_base_uri
    if base_uri is None:
        message = "OSV scanning is disabled because SHARPIT_VULNERABILITIES_OSV_BASE_URI is invalid."
        return DisabledProvider(OSV_ID, DEFAULT_SCANNER, message)
    return OsvVulnerabilityProvider(OsvClient(base_uri, settings.vulnerabilities_request_timeout))


PROVIDERS: tuple[ProviderSpec, ...] = (
    ProviderSpec(OSV_ID, DEFAULT_SCANNER, _osv, ("", "osv.dev")),
    ProviderSpec(NEXUS_IQ_ID, NEXUS_IQ_NAME, create_nexus_iq),
    ProviderSpec(DEPENDENCY_TRACK_ID, DISPLAY_NAME, create_dependency_track),
    ProviderSpec(SNYK_ID, SNYK_NAME, create_snyk),
)


def select_provider(settings: SharpitSettings, masker: Masker) -> VulnerabilityProvider:
    """BootUI ``SpringVulnerabilityProviders.create``: only an OSV id reaches OSV, any other value is disabled."""
    configured = settings.vulnerabilities_provider
    name = configured.strip().lower()
    spec = next((s for s in PROVIDERS if name == s.id or name in s.aliases), None)
    if spec is None:
        return unknown_provider(configured, masker, ", ".join(s.id for s in PROVIDERS))
    return spec.factory(settings)


@dataclass(frozen=True)
class _Scan:
    scanning_enabled: bool
    status: str
    message: str
    scanned_at: int | None
    packages_scanned: int
    packages_skipped: int
    dependencies: list[ScannedDependency]
    scanner: str = DEFAULT_SCANNER
    raw_aliases: Mapping[str, AbstractSet[str]] | None = None
    unreadable: int = 0  # ``InventoryRead.unreadable``: what is in no list, because it could not be read
    folders: int = 0
    limitations: tuple[str, ...] = ()  # of the provider


# BootUI 2.2.0 ``RuntimeReachSummaryDto``: runtime reach comes from Code Inventory, which sharpit does not have
RUNTIME_REACH_UNAVAILABLE: Final[dict[str, Any]] = {
    "available": False,
    "unavailableReason": "Code Inventory panel is disabled.",
    "generation": None,
    "note": None,
    "incompleteReason": None,
}


class VulnerabilityService:
    def __init__(
        self,
        settings: SharpitSettings,
        provider: VulnerabilityProvider | OsvClient,
        epss: EpssClient | None,  # None: its base URI is invalid, so enrichment is skipped
        inventory: Callable[[], list[Package] | InventoryRead],
        dismissals: DismissalStore,
        single_flight: SingleFlight,
    ) -> None:
        self._settings = settings
        if isinstance(provider, OsvClient):
            self._provider: VulnerabilityProvider = OsvVulnerabilityProvider(
                provider, fetch_concurrency=lambda: ADVISORY_FETCH_CONCURRENCY
            )
        else:
            self._provider = provider
        self._osv: OsvClient | None = (
            self._provider.client if isinstance(self._provider, OsvVulnerabilityProvider) else None
        )
        self._epss = epss
        self._inventory = inventory
        self.dismissals = dismissals
        self.vex = CycloneDxVexFile(settings.vulnerabilities_vex_file)
        self._single_flight = single_flight
        self._cached: _Scan | None = None
        self._read: InventoryRead | None = None  # inventory for NOT_SCANNED reports; every scan re-reads it

    @property
    def provider(self) -> VulnerabilityProvider:
        return self._provider

    @property
    def scan_notice(self) -> str:
        """What a scan changes on a remote server, for the report and the tool list; empty when it changes nothing."""
        panel = self._settings.panels.get("vulnerabilities", PanelSettings())
        refused = self._settings.read_only or panel.read_only or not panel.enabled
        if refused or self._disabled_reason() is not None:
            return ""
        notice = getattr(self._provider, "scan_notice", "")
        return f" {notice}" if notice else ""

    def _scanner_name(self) -> str:
        name = self._provider.display_name
        return name.strip() if name and name.strip() else DEFAULT_SCANNER

    def _disabled_reason(self) -> str | None:
        """Why no scan can run (BootUI ``scanSettings``, then the provider), else None; ``OSV_ENABLED`` is for OSV."""
        if not self._settings.vulnerabilities_enabled:
            return (
                f"{self._scanner_name()} scanning is disabled. "
                "Set SHARPIT_VULNERABILITIES_ENABLED=true to allow on-demand scans."
            )
        if self._provider.id == OSV_ID and not self._settings.vulnerabilities_osv_enabled:
            return DISABLED_MESSAGE
        return None if self._provider.enabled else self._provider.disabled_message

    def report(self) -> dict[str, Any]:
        """The cached scan, else the inventory as ``NOT_SCANNED``; dismissals applied. Never networks."""
        cached = self._cached
        if cached is None:
            reason = self._disabled_reason()
            message = _not_scanned_message(self._scanner_name()) + self.scan_notice if reason is None else reason
            cached = self._inventory_only("NOT_SCANNED", message, reason is None)
        return _render(cached, set(self.dismissals.list()), self.vex.decisions())

    def scan(self) -> dict[str, Any]:
        """Run the configured provider (single-flight ``ActionBusy``); DISABLED is returned but never cached."""
        reason = self._disabled_reason()
        if reason is not None:
            result = self._inventory_only("DISABLED", reason, False, refresh=True)
        else:
            result = self._single_flight.run(OPERATION, self._scan_and_cache)
        return _render(result, set(self.dismissals.list()), self.vex.decisions())

    def set_triage(self, key: str, triage: VulnerabilityTriage) -> None:
        self.vex.set(key, triage)
        if key in self.dismissals.list():
            self.dismissals.remove(key)

    def clear_triage(self, key: str) -> None:
        legacy = key in self.dismissals.list()
        try:
            self.vex.clear(key)
        except VexError as exc:
            if exc.status != 409 or not legacy or key in self.vex.decisions():
                raise
        if key in self.dismissals.list():
            self.dismissals.remove(key)

    def _read_inventory(self) -> InventoryRead:
        loaded = self._inventory()
        return loaded if isinstance(loaded, InventoryRead) else InventoryRead(list(loaded))

    def _inventory_only(self, status: str, message: str, enabled: bool, refresh: bool = False) -> _Scan:
        read = self._read
        if read is None or refresh:
            read = self._read = self._read_inventory()
        return _Scan(
            enabled,
            status,
            message,
            None,
            0,
            0,
            [ScannedDependency(p, []) for p in read.packages],
            self._scanner_name(),
            unreadable=read.unreadable,
            folders=read.folders,
        )

    def _scan_and_cache(self) -> _Scan:
        result = self._scan()
        self._cached = result  # inside the call: a ToolGate caller that timed out still gets it cached
        return result

    def _scan(self) -> _Scan:
        settings = self._settings
        scanner = self._scanner_name()
        read = self._read = self._read_inventory()
        packages = read.packages
        scanned_at = int(time.time() * 1000)
        distinct = list(dict.fromkeys(packages))
        max_packages = max(1, settings.vulnerabilities_max_packages)
        max_advisories = max(1, settings.vulnerabilities_max_advisories)
        candidates = distinct[:max_packages]
        skipped = max(0, len(distinct) - max_packages)
        if not candidates:
            notice = self.scan_notice
            message = f"{EMPTY_MESSAGE}{notice}{' Nothing was uploaded, because the list is empty.' if notice else ''}"
            return _Scan(
                True, "SCANNED", message, scanned_at, 0, skipped, [], scanner, {}, read.unreadable, read.folders
            )
        deadline = ScanDeadline(settings.vulnerabilities_scan_timeout)
        request = ScanRequest(
            dependencies=packages,
            candidates=candidates,
            request_timeout=settings.vulnerabilities_request_timeout,
            scan_timeout=settings.vulnerabilities_scan_timeout,
            max_packages=max_packages,
            max_advisories=max_advisories,
            deadline=deadline,
            unreadable=read.unreadable,
        )
        try:
            outcome = self._provider.scan(request)
        except Exception as exc:  # the text can hold a URL with credentials or a token: only the type is logged
            _LOG.warning("sharpit vulnerability provider failed (%s)", type(exc).__name__)
            message = f"{scanner} scan failed because of an unexpected provider error.{self.scan_notice}"
            message += " This scan may already have done so." if self.scan_notice else ""
            outcome = ScanOutcome.error(message, 0, [ScannedDependency(package, []) for package in packages])
        dependencies = list(outcome.dependencies)
        status = outcome.status
        message = outcome.message
        if status != "ERROR":
            status, message = self._enrich_epss(dependencies, deadline, outcome, scanner)
        if status == "SCANNED" and skipped > 0:
            status = "PARTIAL"
        return _Scan(
            True,
            status,
            message,
            scanned_at,
            outcome.packages_scanned,
            skipped,
            dependencies,
            scanner,
            outcome.raw_aliases,
            read.unreadable,
            read.folders,
            outcome.limitations,
        )

    def _enrich_epss(
        self,
        dependencies: list[ScannedDependency],
        deadline: ScanDeadline,
        outcome: ScanOutcome,
        scanner: str,
    ) -> tuple[str, str]:
        status, message = outcome.status, outcome.message
        epss_message = self._apply_epss(dependencies, deadline)
        if deadline.check_expired():
            status = "PARTIAL"
            if outcome.deadline_message is not None:
                message = outcome.deadline_message
            elif message == partial_message(scanner, ()):
                message = partial_message(scanner, ("the scan deadline was reached",))
            elif "scan deadline" not in message:
                message = f"{message} The scan deadline was reached."
        return status, message + epss_message

    def _fetch(self, ids: list[str], deadline: ScanDeadline) -> tuple[dict[str, dict[str, Any]], set[str], int]:
        if not isinstance(self._provider, OsvVulnerabilityProvider):
            raise TypeError("_fetch requires OsvVulnerabilityProvider")
        return self._provider._fetch(ids, deadline)  # pyright: ignore[reportPrivateUsage]

    def _apply_epss(self, dependencies: list[ScannedDependency], deadline: ScanDeadline) -> str:
        """Best-effort EPSS enrichment (BootUI ``applyEpss``/``applyEpssScores``); returns the message suffix."""
        override = self._settings.vulnerabilities_epss_enabled
        if not (self._provider.public_network_default if override is None else override):
            return ""
        if self._epss is None:
            return " EPSS: enrichment skipped because SHARPIT_VULNERABILITIES_EPSS_BASE_URI is invalid."
        findings = [f for d in dependencies for f in d.findings]
        cves = list(dict.fromkeys(cve for f in findings for cve in _cve_ids(f)))
        if not cves:
            return ""
        result = self._epss.scores(cves, deadline)
        for finding in findings:
            best = _best_score(finding, result.scores)
            if best is not None:
                finding.epss_score, finding.epss_percentile = best
        tail = (
            "enrichment was incomplete or unavailable." if result.failed else "remaining CVEs have no available data."
        )
        return f" EPSS: {len(result.scores)} of {len(cves)} requested CVEs have scores; {tail}"


def _not_scanned_message(scanner: str) -> str:
    return f"Dependency inventory loaded. Click Scan with {scanner} to check for known vulnerabilities."


def _cve_ids(finding: Finding) -> list[str]:
    """The finding's own id (OSV records may be CVE records) then its aliases, canonical and distinct."""
    return list(dict.fromkeys(c for c in map(canonical_cve_id, [finding.id, *finding.aliases]) if c is not None))


def _best_score(finding: Finding, scores: Mapping[str, tuple[float, float]]) -> tuple[float, float] | None:
    """The score and percentile of the finding's highest-scored CVE; the id that sorts first decides between equals."""
    best: tuple[str, tuple[float, float]] | None = None
    for cve in _cve_ids(finding):
        score = scores.get(cve)
        if score is not None and (best is None or score[0] > best[1][0] or (score[0] == best[1][0] and cve < best[0])):
            best = (cve, score)
    return None if best is None else best[1]


# --- rendering (DependencyReports.report / applyDismissals / evidence) ---


def _rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def _vulnerability_order(finding: Finding) -> tuple[bool, int, str, str]:
    return finding.dismissed, _rank(finding.severity), finding.id.lower(), finding.id


def _highest(findings: Iterable[Finding]) -> str:
    return min((f.severity for f in findings), key=_rank, default="NONE")


def _known(finding: Finding) -> bool:
    return finding.severity in SEVERITIES and finding.severity != "UNKNOWN"


def _raw_aliases_for(finding: Finding, raw_aliases: Mapping[str, AbstractSet[str]] | None) -> Iterable[str]:
    if raw_aliases is not None:
        direct = raw_aliases.get(finding.id)
        if direct is None:
            direct = raw_aliases.get(finding.id.strip())
        return direct if direct is not None else ()
    return finding.raw_aliases or finding.aliases


def _cluster_severities(
    findings: list[Finding], raw_aliases: Mapping[str, AbstractSet[str]] | None = None
) -> list[str]:
    parent = list(range(len(findings)))
    first_by_alias: dict[str, int] = {}
    for index, finding in enumerate(findings):
        for value in (finding.id, *_raw_aliases_for(finding, raw_aliases)):
            key = value.strip().upper()
            if key:
                _link_alias(key, index, first_by_alias, parent)
    highest_by_cluster: dict[int, str] = {}
    for index, finding in enumerate(findings):
        if finding.dismissed:
            continue
        root = _find_cluster_root(parent, index)
        current = highest_by_cluster.get(root)
        if current is None or _rank(finding.severity) < _rank(current):
            highest_by_cluster[root] = finding.severity
    return list(highest_by_cluster.values())


def _link_alias(key: str, index: int, first_by_alias: dict[str, int], parent: list[int]) -> None:
    existing = first_by_alias.setdefault(key, index)
    if existing != index:
        left = _find_cluster_root(parent, existing)
        right = _find_cluster_root(parent, index)
        if left != right:
            parent[right] = left


def _find_cluster_root(parent: list[int], index: int) -> int:
    while parent[index] != index:
        parent[index] = parent[parent[index]]
        index = parent[index]
    return index


def _unreadable_text(scan: _Scan) -> str:
    named = (
        (scan.unreadable - scan.folders, "installed distribution", "installed distributions"),
        (scan.folders, "folder of the Python path", "folders of the Python path"),
    )
    counted = " and ".join(f"{count} {one if count == 1 else many}" for count, one, many in named if count)
    return f"{counted} could not be read"


def _with_unreadable(scan: _Scan) -> _Scan:
    """A list with gaps is never a finished scan, whatever the provider said about the packages it was given."""
    if not scan.unreadable:
        return scan
    missing = f"{_unreadable_text(scan)} and {'is' if scan.unreadable == 1 else 'are'} missing"
    status = "PARTIAL" if scan.status == "SCANNED" else scan.status
    return _Scan(
        scanning_enabled=scan.scanning_enabled,
        status=status,
        message=f"{scan.message} {missing} from this inventory.",
        scanned_at=scan.scanned_at,
        packages_scanned=scan.packages_scanned,
        packages_skipped=scan.packages_skipped,
        dependencies=scan.dependencies,
        scanner=scan.scanner,
        raw_aliases=scan.raw_aliases,
        unreadable=scan.unreadable,
        folders=scan.folders,
        limitations=scan.limitations,
    )


def _render(scan: _Scan, dismissed: set[str], triage: dict[str, VulnerabilityTriage] | None = None) -> dict[str, Any]:
    scan = _with_unreadable(scan)
    decisions = triage or {}
    rows: list[tuple[Package, str, list[Finding], int, dict[str, Any]]] = []
    active_severities: list[str] = []
    for dep in scan.dependencies:
        name = dep.package.name

        def project(finding: Finding, package_name: str = name):
            key = rule_id(finding.id, package_name)
            decision = decisions.get(key)
            if decision is not None:
                return replace(finding, dismissed=decision.suppresses, triage=decision.to_dto())
            if key in dismissed:
                return replace(
                    finding,
                    dismissed=True,
                    triage={"state": "DISMISSED", "vexState": None, "justification": None},
                )
            return replace(finding, dismissed=False, triage=None)

        marked = sorted((project(f) for f in dep.findings), key=_vulnerability_order)
        active = [f for f in marked if not f.dismissed]
        cluster_severities = _cluster_severities(marked, scan.raw_aliases)
        active_severities.extend(cluster_severities)
        assessment = make_assessment(dep.query_complete, dep.detail_complete, dep.unassessed_ids)
        rows.append((dep.package, _highest(active), marked, len(cluster_severities), assessment))
    version_key = functools.cmp_to_key(compare_versions)
    rows.sort(key=lambda r: (_rank(r[1]), r[0].name.lower(), r[0].name, version_key(r[0].version)))
    total = len(rows)
    return {
        "scanningEnabled": scan.scanning_enabled,
        "total": total,
        "vulnerable": sum(1 for r in rows if r[3] > 0),
        "severityCounts": severity_counts(((s, 1) for s in active_severities), SEVERITIES),
        "scan": {
            "scanner": scan.scanner,
            "status": scan.status,
            "message": scan.message,
            "scannedAt": scan.scanned_at,
            "packagesScanned": scan.packages_scanned,
            "packagesSkipped": scan.packages_skipped,
            "vulnerabilitiesFound": sum(r[3] for r in rows),
        },
        "coverage": {
            "status": "INCOMPLETE" if scan.unreadable else "COMPLETE",
            "archivesFound": total + scan.unreadable,
            "archivesIdentified": total,
            "archivesUnidentified": scan.unreadable,
            "unidentifiedArchives": [],  # counted only: what cannot be read has no name, only a path
            "unidentifiedArchivesTruncated": scan.unreadable > 0,
            "archivesFirstParty": 0,
            "firstPartyArchives": [],
            "firstPartyArchivesTruncated": False,
        },
        "dependencies": [
            {
                "groupId": "pypi",
                "artifactId": pkg.name,
                "version": pkg.version,
                "packageName": pkg.name,
                "source": _SOURCE,
                "vulnerabilityCount": active_count,
                "highestSeverity": highest,
                "vulnerabilities": [f.to_dto() for f in marked],
                "assessment": assessment,
                "runtimeReach": None,
                "license": pkg.license,
            }
            for pkg, highest, marked, active_count, assessment in rows
        ],
        "evidence": _evidence(scan),
        "runtimeReach": dict(RUNTIME_REACH_UNAVAILABLE),
    }


def _evidence(scan: _Scan) -> dict[str, Any]:
    """BootUI ``DependencyReports.evidence`` (dismissals do not change it)."""
    if scan.status not in ("SCANNED", "PARTIAL"):
        return evidence()
    deps = scan.dependencies
    usable = any(
        (d.query_complete and d.detail_complete and all(map(_known, d.findings))) or any(map(_known, d.findings))
        for d in deps
    )
    limitations = list(scan.limitations)
    if any(not d.query_complete for d in deps):
        limitations.append("Some dependency queries were not completed.")
    if any(d.query_complete and not d.detail_complete for d in deps):
        limitations.append("Some advisory details were unavailable or could not be fully interpreted.")
    if scan.unreadable:
        limitations.append(f"Dependency inventory coverage is incomplete: {_unreadable_text(scan)}.")
    if scan.packages_skipped > 0:
        limitations.append("Some inventory packages were excluded by the scan limit.")
    if any(not _known(f) for d in deps for f in d.findings):
        limitations.append("Findings with unknown severity are excluded from score penalties.")
    if scan.status == "PARTIAL" and not limitations:
        limitations.append("The vulnerability scan did not complete within its configured limits.")
    return evidence(usable, not limitations, limitations)
