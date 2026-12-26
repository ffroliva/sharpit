"""Sonatype Nexus IQ (Sonatype Lifecycle) provider (port of BootUI ``NexusIqVulnerabilityProvider``).

Asks the server for the security data of the installed packages in batches, then for the details of each advisory. It
needs no registered application; with the id of one, it also asks for the versions that Nexus IQ suggests. User name and
token are held by closures only, so no attribute or ``repr`` shows them. The transport replaces the token and the
encoded pair in every text the server sends, but not the user name: it can be a word that the answer needs.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import quote

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.nexus_iq_wire import (
    Component,
    Detail,
    UnexpectedAnswer,
    package_url,
    read_application,
    read_components,
    read_detail,
    read_remediation,
    to_finding,
)
from sharpit.engine.collectors.vulns.provider import (
    DisabledProvider,
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_support import (
    coordinate,
    failure,
    failure_text,
    partial_message,
    run_workers,
)
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    parse_credentialed_base_uri,
)
from sharpit.settings import SharpitSettings

NEXUS_IQ_ID = "nexus-iq"
NEXUS_IQ_NAME = "Sonatype Nexus IQ"
_SETTING = "SHARPIT_VULNERABILITIES_NEXUS_IQ_"
_COMPONENT_BATCH_SIZE = 100
_FETCH_CONCURRENCY = 10
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_MAX_DETAIL_BYTES = 1024 * 1024
_NOT_A_CREDENTIAL = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")  # control characters, and what UTF-8 cannot encode
_STATUS_CAUSES = {
    401: f"authentication failed; check {_SETTING}USERNAME and {_SETTING}TOKEN",
    403: "insufficient permissions for the configured user/token",
    429: "rate limit exceeded",
}


@dataclass
class _Components:
    """The answers of the batches; ``failed`` packages have none, because of ``note``."""

    by_package: dict[Package, Component] = field(default_factory=dict[Package, Component])
    failed: int = 0
    note: str | None = None


@dataclass(frozen=True)
class _Details:
    by_reference: dict[str, Detail]
    failed: int
    capped: bool
    note: str | None


@dataclass
class _Remediation:
    """The suggested versions; ``missing`` packages have advisories and got no usable answer."""

    versions: dict[Package, list[str]] = field(default_factory=dict[Package, "list[str]"])
    missing: set[Package] = field(default_factory=set[Package])
    capped: bool = False
    reason: str | None = None
    note: str | None = None


def create_nexus_iq(settings: SharpitSettings) -> VulnerabilityProvider:
    """The provider, or a disabled one that names the first setting that is missing or invalid."""
    base_uri = settings.vulnerabilities_nexus_iq_base_uri or ""
    username = settings.vulnerabilities_nexus_iq_username or ""
    token = settings.vulnerabilities_nexus_iq_token or ""
    application = settings.vulnerabilities_nexus_iq_application_id or ""
    stage = settings.vulnerabilities_nexus_iq_stage_id or ""
    reason = _disabled_reason(base_uri, username, token, {"APPLICATION_ID": application, "STAGE_ID": stage})
    if reason is not None:
        return DisabledProvider(NEXUS_IQ_ID, NEXUS_IQ_NAME, f"{NEXUS_IQ_NAME} scanning {reason}")

    def connect(deadline: ScanDeadline, timeout: float) -> ProviderTransport:
        pair = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        headers = {"Authorization": f"Basic {pair}"}
        # the pair also in the URL-safe alphabet, and both without the padding, which some encoders leave out
        unpadded = pair.rstrip("=")
        secrets = (token, unpadded, unpadded.replace("+", "-").replace("/", "_"))
        return ProviderTransport(base_uri, headers, deadline, timeout=timeout, secrets=secrets)

    return NexusIqVulnerabilityProvider(connect, application, stage)


def _disabled_reason(base_uri: str, username: str, token: str, others: Mapping[str, str]) -> str | None:
    if not base_uri:
        return f"requires {_SETTING}BASE_URI."
    if parse_credentialed_base_uri(base_uri) is None:
        return f"is disabled because {_SETTING}BASE_URI is invalid. {CREDENTIALED_BASE_URI_RULE}"
    if not username or not token:
        return f"requires {_SETTING}USERNAME and {_SETTING}TOKEN."
    if ":" in username:
        return f"is disabled because {_SETTING}USERNAME contains a colon, which ends the user name of a Basic login."
    for name, value in {"USERNAME": username, "TOKEN": token, **others}.items():
        if _NOT_A_CREDENTIAL.search(value):
            return f"is disabled because {_SETTING}{name} contains a control character or invalid text."
    return None


class NexusIqVulnerabilityProvider:
    id = NEXUS_IQ_ID
    display_name = NEXUS_IQ_NAME
    enabled = True
    disabled_message = ""
    public_network_default = False

    def __init__(
        self, connect: Callable[[ScanDeadline, float], ProviderTransport], application: str = "", stage: str = ""
    ) -> None:
        self._connect, self._application, self._stage = connect, application, stage

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deadline = request.deadline if request.deadline is not None else ScanDeadline(request.scan_timeout)
        transport = self._connect(deadline, request.request_timeout)
        components = _query_components(transport, request.candidates)
        if components.note is not None and not components.by_package:
            return failure(NEXUS_IQ_NAME, request, components.note)
        details = _fetch_details(transport, components, request.max_advisories, deadline)
        remediation = _Remediation()
        vulnerable = [package for package, component in components.by_package.items() if component.issues]
        if self._application and vulnerable:
            remediation = self._fetch_remediation(transport, vulnerable, request.max_advisories, deadline)
        return _outcome(request, components, details, remediation, deadline.check_expired())

    def _fetch_remediation(
        self, transport: ProviderTransport, packages: list[Package], limit: int, deadline: ScanDeadline
    ) -> _Remediation:
        """BootUI ``fetchRemediations``, which asks for one package at a time."""
        result = _Remediation(missing=set(packages), capped=len(packages) > limit)
        try:
            application = self._resolve_application(transport)
        except (ProviderHttpError, UnexpectedAnswer) as error:
            result.reason, result.note = "the Nexus IQ remediation lookup failed", _cause(error)
            return result
        if application is None:
            result.reason = (
                f"the application of {_SETTING}APPLICATION_ID was not found and remediation versions were skipped"
            )
            return result
        asked = packages[: max(1, limit)]
        calls = [partial(self._remediation, transport, application, package) for package in asked]
        fetched = run_workers(calls, _FETCH_CONCURRENCY, deadline)
        result.versions = {
            package: found for package, found in zip(asked, fetched, strict=True) if isinstance(found, list)
        }
        result.missing -= result.versions.keys()
        result.note = next((text for text in fetched if isinstance(text, str)), None)
        failures = len(asked) - len(result.versions)
        if failures:
            result.reason = f"{failures} remediation {'lookup' if failures == 1 else 'lookups'} failed"
        return result

    def _resolve_application(self, transport: ProviderTransport) -> str | None:
        what = f"{NEXUS_IQ_NAME} application lookup"
        query = {"publicId": self._application}
        answer = transport.get_json("/api/v2/applications", query, _MAX_DETAIL_BYTES, what)
        return read_application(answer, self._application)

    def _remediation(self, transport: ProviderTransport, application: str, package: Package) -> list[str] | str:
        """The suggested versions, or why there are none."""
        what = f"{NEXUS_IQ_NAME} component remediation lookup"
        path = f"/api/v2/components/remediation/application/{application}"
        query = {"stageId": self._stage} if self._stage else None
        body = {"packageUrl": package_url(package)}
        try:
            answer = transport.send_json("POST", path, body, _MAX_DETAIL_BYTES, what, query=query)
            return read_remediation(answer, package.name, package.version)
        except (ProviderHttpError, UnexpectedAnswer) as error:
            return _cause(error)


def _cause(error: ProviderHttpError | UnexpectedAnswer) -> str:
    return failure_text(error, _STATUS_CAUSES) if isinstance(error, ProviderHttpError) else str(error)


def _query_components(transport: ProviderTransport, candidates: Sequence[Package]) -> _Components:
    """BootUI ``queryComponentDetails``: the first refused batch is the last one."""
    result = _Components()
    what = f"{NEXUS_IQ_NAME} component details query"
    for start in range(0, len(candidates), _COMPONENT_BATCH_SIZE):
        batch = candidates[start : start + _COMPONENT_BATCH_SIZE]
        body = {"components": [{"packageUrl": package_url(package)} for package in batch]}
        asked = [coordinate(package.name, package.version) for package in batch]
        try:
            answer = transport.send_json("POST", "/api/v2/components/details", body, _MAX_RESPONSE_BYTES, what)
            read = read_components(answer, asked)
        except (ProviderHttpError, UnexpectedAnswer) as error:
            result.note = _cause(error)
            result.failed += len(candidates) - start
            break
        result.by_package |= {package: found for package, found in zip(batch, read, strict=True) if found is not None}
        if None in read:
            result.note = f"{NEXUS_IQ_NAME} did not return the requested components in their order."
            result.failed += read.count(None)
    return result


def _fetch_details(
    transport: ProviderTransport, components: _Components, limit: int, deadline: ScanDeadline
) -> _Details:
    listed = (issue.reference for component in components.by_package.values() for issue in component.issues)
    references = list(dict.fromkeys(listed))
    wanted = references[:limit]
    fetched = run_workers([partial(_detail, transport, item) for item in wanted], _FETCH_CONCURRENCY, deadline)
    details = {reference: found for reference, found in zip(wanted, fetched, strict=True) if isinstance(found, Detail)}
    note = next((text for text in fetched if isinstance(text, str)), None)
    return _Details(details, len(wanted) - len(details), len(references) > limit, note)


def _detail(transport: ProviderTransport, reference: str) -> Detail | str:
    """The details, or why there are none."""
    what = f"{NEXUS_IQ_NAME} advisory detail lookup"
    try:
        answer = transport.get_json(
            f"/api/v2/vulnerabilities/{quote(reference, safe='')}", None, _MAX_DETAIL_BYTES, what
        )
    except ProviderHttpError as error:
        return _cause(error)
    return read_detail(answer, reference) or f"{what} did not return the requested advisory."


def _outcome(
    request: ScanRequest, components: _Components, details: _Details, remediation: _Remediation, expired: bool
) -> ScanOutcome:
    dependencies: list[ScannedDependency] = []
    for package in request.dependencies:
        component = components.by_package.get(package)
        if component is None:
            dependencies.append(ScannedDependency(package, []))
            continue
        found = [(issue, details.by_reference.get(issue.reference)) for issue in component.issues]
        detailed = component.complete and component.known and all(detail is not None for _issue, detail in found)
        detailed = detailed and package not in remediation.missing
        versions = remediation.versions.get(package, [])
        findings = [to_finding(issue, detail, versions) for issue, detail in found]
        dependencies.append(ScannedDependency(package, findings, component.complete, detailed))
    limited = len(set(request.candidates)) < len(set(request.dependencies)) or details.capped or remediation.capped
    reasons = _reasons(limited, expired, components, details)
    if remediation.reason is not None:
        reasons.append(remediation.reason)
    notes = dict.fromkeys(filter(None, (components.note, details.note, remediation.note)))
    message = " ".join((partial_message(NEXUS_IQ_NAME, reasons), *notes))
    return ScanOutcome("PARTIAL" if reasons else "SCANNED", message, len(components.by_package), dependencies)


def _reasons(limited: bool, expired: bool, components: _Components, details: _Details) -> list[str]:
    """BootUI ``buildMessage``."""
    reasons: list[str] = []
    if limited:
        reasons.append("configured package or advisory limits were applied")
    if expired:
        reasons.append("the scan deadline was reached")
    if components.failed:
        noun = "component query was" if components.failed == 1 else "component queries were"
        reasons.append(f"{components.failed} {noun} not completed")
    if details.failed:
        reasons.append(f"{details.failed} advisory detail {'fetch' if details.failed == 1 else 'fetches'} failed")
    unreadable = sum(not component.complete for component in components.by_package.values())
    if unreadable:
        noun = "component" if unreadable == 1 else "components"
        reasons.append(f"the security data of {unreadable} {noun} could not be read in full")
    if not all(component.known for component in components.by_package.values()):
        reasons.append("some components were unrecognized by Nexus IQ")
    return reasons
