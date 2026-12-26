"""OWASP Dependency-Track provider, read mode (port of BootUI ``DependencyTrackVulnerabilityProvider``).

Reads one project's components and findings with the configured API key and never writes to the server. The key is held
by closures only, so no attribute or ``repr`` shows it, and it is replaced in every text the server sends back.

Adaptation: Dependency-Track 4 answers a findings request with every finding, whatever page is asked for, so they are
read with one request. A list that was not read in full is ``PARTIAL``, never complete.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.dependency_track_wire import (
    Coordinate,
    Findings,
    as_object,
    component_coordinate,
    coordinate,
    read_findings,
    text_field,
)
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.provider import (
    DisabledProvider,
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_support import partial_message
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    is_header_value,
    parse_credentialed_base_uri,
)
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings import SharpitSettings

DEPENDENCY_TRACK_ID = "dependency-track"
DISPLAY_NAME = "OWASP Dependency-Track"
_SETTING = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_COMPONENT_PAGE_SIZE = 500
_FINDING_PAGE_SIZE = 200
_MAX_PAGES = 20
_STATUS_CAUSES = {
    401: f"authentication failed; check {_SETTING}API_KEY",
    403: "API key lacks required permissions such as VIEW_PORTFOLIO / VIEW_VULNERABILITY",
    404: "the project was not found in Dependency-Track; check the project settings and the base URI",
    429: "rate limit exceeded",
}


@dataclass(frozen=True)
class _Project:
    uuid: str | None
    name: str
    version: str


@dataclass(frozen=True)
class _Components:
    coordinates: set[Coordinate]
    complete: bool


def create_dependency_track(settings: SharpitSettings) -> VulnerabilityProvider:
    """The provider, or a disabled one that names the first setting that is missing or invalid."""
    project = _Project(
        settings.vulnerabilities_dependency_track_project_uuid,
        settings.vulnerabilities_dependency_track_project_name or "",
        settings.vulnerabilities_dependency_track_project_version or "",
    )
    reason = _disabled_reason(settings, project)
    if reason is not None:
        return DisabledProvider(DEPENDENCY_TRACK_ID, DISPLAY_NAME, f"{DISPLAY_NAME} {reason}")
    base_uri = settings.vulnerabilities_dependency_track_base_uri or ""
    api_key = settings.vulnerabilities_dependency_track_api_key or ""
    masker = Masker(Exposure.FULL, False, api_key)

    def connect(deadline: ScanDeadline, timeout: float) -> ProviderTransport:
        return ProviderTransport(base_uri, {"X-Api-Key": api_key}, deadline, timeout=timeout)

    def hide(text: str) -> str:
        return masker.mask_text(text) or ""

    include_suppressed = settings.vulnerabilities_dependency_track_include_suppressed
    return DependencyTrackVulnerabilityProvider(connect, hide, project, include_suppressed)


def _disabled_reason(settings: SharpitSettings, project: _Project) -> str | None:
    base_uri = settings.vulnerabilities_dependency_track_base_uri
    api_key = settings.vulnerabilities_dependency_track_api_key
    if base_uri is None:
        return f"scanning requires {_SETTING}BASE_URI."
    if parse_credentialed_base_uri(base_uri) is None:
        return f"scanning is disabled because {_SETTING}BASE_URI is invalid. {CREDENTIALED_BASE_URI_RULE}"
    if api_key is None:
        return f"scanning requires {_SETTING}API_KEY."
    if not is_header_value(api_key):
        return f"scanning is disabled because {_SETTING}API_KEY contains a character that no HTTP header holds."
    if project.uuid is not None:
        valid = _UUID.fullmatch(project.uuid) is not None
        return None if valid else f"{_SETTING}PROJECT_UUID must be a valid 36-character UUID."
    if not project.name or not project.version:
        return f"scanning requires either {_SETTING}PROJECT_UUID or both PROJECT_NAME and PROJECT_VERSION."
    return None


class DependencyTrackVulnerabilityProvider:
    id = DEPENDENCY_TRACK_ID
    display_name = DISPLAY_NAME
    enabled = True
    disabled_message = ""
    public_network_default = False  # no EPSS request on its own: Dependency-Track sends its own EPSS values

    def __init__(
        self,
        connect: Callable[[ScanDeadline, float], ProviderTransport],
        hide: Callable[[str], str],
        project: _Project,
        include_suppressed: bool,
    ) -> None:
        self._connect = connect
        self._hide = hide
        self._project = project
        self._include_suppressed = include_suppressed

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deadline = request.deadline if request.deadline is not None else ScanDeadline(request.scan_timeout)
        transport = self._connect(deadline, request.request_timeout)
        try:
            project_uuid = self._project.uuid or self._lookup_project(transport)
            if project_uuid is None:
                return _failure(request, f"{DISPLAY_NAME} project lookup did not return a valid project UUID.")
            components = _fetch_components(transport, project_uuid)
            findings = self._fetch_findings(transport, project_uuid, request.max_advisories)
        except ProviderHttpError as error:
            return _failure(request, _failure_text(error))
        return _outcome(request, components, findings, deadline.check_expired())

    def _lookup_project(self, transport: ProviderTransport) -> str | None:
        query = {"name": self._project.name, "version": self._project.version}
        what = f"{DISPLAY_NAME} project lookup"
        found = text_field(transport.get_json("/api/v1/project/lookup", query, _MAX_RESPONSE_BYTES, what), "uuid")
        return found if found is not None and _UUID.fullmatch(found) else None

    def _fetch_findings(self, transport: ProviderTransport, project_uuid: str, max_advisories: int) -> Findings:
        suppressed = "true" if self._include_suppressed else "false"
        query = {"suppressed": suppressed, "pageNumber": 1, "pageSize": _FINDING_PAGE_SIZE}
        what = f"{DISPLAY_NAME} project findings lookup"
        try:
            items, total = transport.get_page(
                f"/api/v1/finding/project/{project_uuid}", query, _MAX_RESPONSE_BYTES, what
            )
        except ProviderHttpError as error:
            if error.kind != "too-large":
                raise
            return Findings({}, False, False)
        findings = read_findings(items, self._include_suppressed, max_advisories)
        shown = {
            package: {vuln_id: self._hidden(finding) for vuln_id, finding in found.items()}
            for package, found in findings.by_package.items()
        }
        # a total below what was received says nothing, and a full page may then be a cut list
        cut = total > len(items) if total is not None and total >= len(items) else len(items) == _FINDING_PAGE_SIZE
        return Findings(shown, findings.complete and not cut, findings.capped)

    def _hidden(self, finding: Finding) -> Finding:
        """``finding`` without the API key, for a server that repeats it."""
        hide = self._hide
        return replace(
            finding,
            id=hide(finding.id),
            summary=hide(finding.summary or "") or None,
            details=hide(finding.details or "") or None,
            aliases=[hide(alias) for alias in finding.aliases],
            references=[hide(url) for url in finding.references],
            raw_aliases=tuple(hide(alias) for alias in finding.raw_aliases),
        )


def _fetch_components(transport: ProviderTransport, project_uuid: str) -> _Components:
    path = f"/api/v1/component/project/{project_uuid}"
    coordinates: set[Coordinate] = set()
    received, previous = 0, None
    for page in range(1, _MAX_PAGES + 1):
        query = {"pageNumber": page, "pageSize": _COMPONENT_PAGE_SIZE}
        try:
            items, total = transport.get_page(
                path, query, _MAX_RESPONSE_BYTES, f"{DISPLAY_NAME} project components lookup"
            )
        except ProviderHttpError as error:
            if error.kind == "too-large" or (error.kind == "deadline" and page > 1):
                return _Components(coordinates, False)
            raise
        if items == previous:  # a server that ignores the page: more pages would hold nothing new
            return _Components(coordinates, False)
        coordinates.update(key for item in items if (key := component_coordinate(as_object(item))) is not None)
        received, previous = received + len(items), items
        if received == total or len(items) < _COMPONENT_PAGE_SIZE:
            return _Components(coordinates, total is None or total <= received)
    return _Components(coordinates, False)


def _failure(request: ScanRequest, cause: str) -> ScanOutcome:
    packages = [ScannedDependency(package, []) for package in request.dependencies]
    return ScanOutcome.error(f"{DISPLAY_NAME} scan failed: {cause}", 0, packages)


def _failure_text(error: ProviderHttpError) -> str:
    cause = _STATUS_CAUSES.get(error.status or 0)
    return str(error) if cause is None else f"{str(error).removesuffix('.')} ({cause})."


def _outcome(request: ScanRequest, components: _Components, findings: Findings, expired: bool) -> ScanOutcome:
    complete = components.complete and findings.complete
    candidates = set(request.candidates)
    dependencies: list[ScannedDependency] = []
    missing: set[Coordinate] = set()
    for package in request.dependencies:
        key = coordinate(package.name, package.version)
        found = findings.by_package.get(key)
        in_project = found is not None or key in components.coordinates
        if package in candidates and not in_project:
            missing.add(key)
        assessed = complete and package in candidates
        detailed = assessed and in_project and not findings.capped
        dependencies.append(ScannedDependency(package, list((found or {}).values()), assessed, detailed))
    limited = len(candidates) < len(set(request.dependencies)) or findings.capped
    # a package may be on a page that was not read
    reasons = _reasons(limited, expired, complete, len(missing) if components.complete else 0)
    status = "PARTIAL" if reasons else "SCANNED"
    return ScanOutcome(status, partial_message(DISPLAY_NAME, reasons), len(candidates), dependencies)


def _reasons(limited: bool, expired: bool, complete: bool, missing: int) -> list[str]:
    reasons: list[str] = []
    if limited:
        reasons.append("configured package or advisory limits were applied")
    if expired:
        reasons.append("the scan deadline was reached")
    if not complete:
        reasons.append("the project's components or findings were not read in full")
    if missing:
        noun = "local dependency is" if missing == 1 else "local dependencies are"
        reasons.append(f"{missing} {noun} not present in the Dependency-Track project BOM")
    return reasons
