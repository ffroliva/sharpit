"""OWASP Dependency-Track provider (port of BootUI ``DependencyTrackVulnerabilityProvider``).

Reads one project's components and findings with the configured API key by default, and optionally uploads a full
CycloneDX 1.5 component BOM before reading when ``upload-bom`` is enabled. The key is held by closures only, so no
attribute or ``repr`` shows it, and the transport replaces it in every text the server sends.

A list that was not read in full is ``PARTIAL``, never complete.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.dependency_track_upload import (
    PROCESSED,
    UNCONFIRMED,
    UploadError,
    UploadResult,
    UploadTarget,
    shown_setting,
    upload_bom,
)
from sharpit.engine.collectors.vulns.dependency_track_wire import Findings, component_coordinate, read_findings
from sharpit.engine.collectors.vulns.provider import (
    DisabledProvider,
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_support import (
    UUID,
    Coordinate,
    as_object,
    coordinate,
    failure,
    failure_text,
    limit_reasons,
    partial_message,
    text_field,
)
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    is_header_value,
    parse_credentialed_base_uri,
)
from sharpit.settings import SharpitSettings

_LOG = logging.getLogger("sharpit")
DEPENDENCY_TRACK_ID = "dependency-track"
DISPLAY_NAME = "OWASP Dependency-Track"
_SETTING = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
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


class _Pages:
    """The pages of one project list, without the entries an earlier page held.

    Dependency-Track 4 answers every page of the findings with the whole list, and a server may send fewer entries than
    asked for. So the list ends at the server's count; without a usable count it ends at an empty page, or at a repeated
    one that is shorter than asked for. A count that changes means that entries moved between the pages, and one may
    be in none of them. After the iteration, ``complete`` says whether that end was reached.
    """

    def __init__(self, transport: ProviderTransport, path: str, query: dict[str, str], size: int, what: str) -> None:
        self._transport, self._path, self._query, self._size = transport, path, query, size
        self._what = f"{DISPLAY_NAME} {what} lookup"
        self.complete = False
        self.cause: str | None = None

    def __iter__(self) -> Iterator[list[Any]]:
        seen: set[int] = set()
        received, counts = 0, set[int | None]()
        for page in range(1, _MAX_PAGES + 1):
            fetched = self._fetch(page)
            if fetched is None:
                return
            items, total = fetched
            counts.add(total)
            if len(counts) > 1:
                self.cause = "the server's count changed between two pages"
            entries = [(hash(repr(item)), item) for item in items]
            fresh = [item for entry, item in entries if entry not in seen]
            seen.update(entry for entry, _item in entries)
            received += len(fresh)
            yield fresh
            if received == total:
                self.complete = self.cause is None
                return
            if not fresh:
                counted = total is not None and total > received
                self.complete = self.cause is None and not counted and len(items) < self._size
                return

    def _fetch(self, page: int) -> tuple[list[Any], int | None] | None:
        """One page and the server's count; None when the list is cut off here, which leaves the pages before it."""
        query = {**self._query, "pageNumber": page, "pageSize": self._size}
        try:
            return self._transport.get_page(self._path, query, _MAX_RESPONSE_BYTES, self._what)
        except ProviderHttpError as error:
            if error.kind == "too-large":
                self.cause = f"an answer was larger than {_MAX_RESPONSE_BYTES} bytes"
            if error.kind == "too-large" or (error.kind == "deadline" and page > 1):
                return None
            raise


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
    base_uri = parse_credentialed_base_uri(settings.vulnerabilities_dependency_track_base_uri) or ""
    api_key = settings.vulnerabilities_dependency_track_api_key or ""

    def connect(deadline: ScanDeadline, timeout: float) -> ProviderTransport:
        return ProviderTransport(base_uri, {"X-Api-Key": api_key}, deadline, timeout=timeout)

    upload = (
        UploadTarget(
            label=_target_label(settings, project, urlsplit(base_uri).netloc, api_key),
            project_uuid=project.uuid,
            project_name=project.name,
            project_version=project.version,
            auto_create=settings.vulnerabilities_dependency_track_auto_create,
        )
        if settings.vulnerabilities_dependency_track_upload_bom
        else None
    )
    include_suppressed = settings.vulnerabilities_dependency_track_include_suppressed
    return DependencyTrackVulnerabilityProvider(connect, project, include_suppressed, upload=upload)


def _target_label(settings: SharpitSettings, project: _Project, host: str, api_key: str) -> str:
    if project.uuid is not None:
        return f"{host} (project {project.uuid})"
    credentials = (api_key, settings.authentication_token or "", settings.identity_key or "")
    name, version = (shown_setting(text, credentials) for text in (project.name, project.version))
    return f"{host} (project '{name}' version '{version}')"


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
        valid = UUID.fullmatch(project.uuid) is not None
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
        project: _Project,
        include_suppressed: bool,
        *,
        upload: UploadTarget | None = None,
    ) -> None:
        self._connect = connect
        self._project = project
        self._include_suppressed = include_suppressed
        self._upload = upload
        self.scan_notice = "" if upload is None else upload.announcement()

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deadline = request.active_deadline()
        transport = self._connect(deadline, request.request_timeout)
        if self._upload is None:
            return self._read(transport, request, deadline)
        try:
            upload = upload_bom(transport, self._upload, request, deadline)
        except UploadError as error:
            return failure(DISPLAY_NAME, request, str(error))
        if not upload.uploaded:
            return self._read_after_refusal(transport, request, deadline, upload)
        sent = self._upload.sent() + PROCESSED * upload.completed
        if upload.deadline_expired:
            deps = [ScannedDependency(package, []) for package in request.dependencies]
            outcome = ScanOutcome.partial(partial_message(DISPLAY_NAME, [upload.reason or ""]), 0, deps)
        else:
            outcome = self._read(transport, request, deadline, upload)
        # PARTIAL as for a package that Snyk does not confirm or Nexus IQ does not recognize
        status = "PARTIAL" if outcome.status == "SCANNED" else outcome.status
        return ScanOutcome(
            status=status,
            message=outcome.message + sent,
            packages_scanned=outcome.packages_scanned,
            dependencies=outcome.dependencies,
            raw_aliases=outcome.raw_aliases,
            deadline_message=outcome.deadline_message,
            limitations=(UNCONFIRMED,),
        )

    def _read_after_refusal(
        self, transport: ProviderTransport, request: ScanRequest, deadline: ScanDeadline, upload: UploadResult
    ) -> ScanOutcome:
        """The project as it is; a step that fails here does not hide why nothing was uploaded."""
        try:
            outcome = self._read(transport, request, deadline, upload)
        except Exception as error:  # the service's text for it says that the list may have been sent
            _LOG.warning("sharpit vulnerability provider failed (%s)", type(error).__name__)
            message = f"{DISPLAY_NAME} scan failed because of an unexpected provider error."
            outcome = ScanOutcome.error(
                message, 0, [ScannedDependency(package, []) for package in request.dependencies]
            )
        if outcome.status != "ERROR":
            return outcome  # the refusal is one of its reasons
        reason = upload.reason or ""
        return ScanOutcome(
            status=outcome.status,
            message=f"{outcome.message} {reason[:1].upper()}{reason[1:]}.",
            packages_scanned=outcome.packages_scanned,
            dependencies=outcome.dependencies,
            raw_aliases=outcome.raw_aliases,
            deadline_message=outcome.deadline_message,
            limitations=outcome.limitations,
        )

    def _read(
        self,
        transport: ProviderTransport,
        request: ScanRequest,
        deadline: ScanDeadline,
        upload: UploadResult | None = None,
    ) -> ScanOutcome:
        try:
            project_uuid = self._project.uuid or self._lookup_project(transport)
            if project_uuid is None:
                cause = f"{DISPLAY_NAME} project lookup did not return a valid project UUID."
                return failure(DISPLAY_NAME, request, cause)
            path = f"/api/v1/component/project/{project_uuid}"
            components = _Pages(transport, path, {}, _COMPONENT_PAGE_SIZE, "project components")
            in_bom = {key for page in components for item in page if (key := component_coordinate(as_object(item)))}
            path = f"/api/v1/finding/project/{project_uuid}"
            query = {"suppressed": str(self._include_suppressed).lower()}
            pages = _Pages(transport, path, query, _FINDING_PAGE_SIZE, "project findings")
            findings = read_findings(pages, self._include_suppressed, request.max_advisories)
        except ProviderHttpError as error:
            return failure(DISPLAY_NAME, request, failure_text(error, _STATUS_CAUSES))
        return _outcome(request, components, in_bom, pages, findings, deadline.check_expired(), upload)

    def _lookup_project(self, transport: ProviderTransport) -> str | None:
        query = {"name": self._project.name, "version": self._project.version}
        what = f"{DISPLAY_NAME} project lookup"
        found = text_field(transport.get_json("/api/v1/project/lookup", query, _MAX_RESPONSE_BYTES, what), "uuid")
        return found if found is not None and UUID.fullmatch(found) else None


def _outcome(
    request: ScanRequest,
    components: _Pages,
    in_bom: set[Coordinate],
    pages: _Pages,
    findings: Findings,
    expired: bool,
    upload: UploadResult | None = None,
) -> ScanOutcome:
    # the pages after the advisory limit are left out by the limit, which has its own reason
    complete = components.complete and findings.complete and (pages.complete or findings.capped)
    upload_complete = upload is None or not upload.uploaded or upload.completed
    candidates = set(request.candidates)
    dependencies: list[ScannedDependency] = []
    missing: set[Coordinate] = set()
    for package in request.dependencies:
        key = coordinate(package.name, package.version)
        found = findings.by_package.get(key)
        in_project = found is not None or key in in_bom
        if package in candidates and not in_project:
            missing.add(key)
        assessed = complete and package in candidates
        detailed = assessed and in_project and not findings.capped and upload_complete
        dependencies.append(ScannedDependency(package, list((found or {}).values()), assessed, detailed))
    limited = len(candidates) < len(set(request.dependencies)) or findings.capped
    reasons = _reasons(components, pages, findings, missing, limited=limited, expired=expired, complete=complete)
    if upload is not None and upload.reason is not None:
        reasons.append(upload.reason)
    status = "PARTIAL" if reasons else "SCANNED"
    return ScanOutcome(status, partial_message(DISPLAY_NAME, reasons), len(candidates), dependencies)


def _reasons(
    components: _Pages,
    pages: _Pages,
    findings: Findings,
    missing: set[Coordinate],
    *,
    limited: bool,
    expired: bool,
    complete: bool,
) -> list[str]:
    """Why the answer is not complete; empty when it is."""
    reasons = limit_reasons(limited, expired)
    if not complete:
        unread = None if findings.complete else "a finding has no package, version or advisory id"
        causes = list(dict.fromkeys(filter(None, (components.cause, pages.cause, unread))))
        shown = f" ({', '.join(causes)})" if causes else ""
        reasons.append(f"the project's components or findings were not read in full{shown}")
    if missing and components.complete:  # else a package may be on a page that was not read
        noun = "local dependency is" if len(missing) == 1 else "local dependencies are"
        reasons.append(f"{len(missing)} {noun} not present in the Dependency-Track project BOM")
    return reasons
