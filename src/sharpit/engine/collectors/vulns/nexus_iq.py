"""Sonatype Nexus IQ (Sonatype Lifecycle) provider (port of BootUI ``NexusIqVulnerabilityProvider``).

Asks the server for the security data of the installed packages in batches, then for the details of each advisory. It
needs no registered application. User name and token are held by closures only, so no attribute or ``repr`` shows them,
and the transport replaces both, and the pair as the Basic header sends it, in every text the server sends.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Sequence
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
    read_components,
    read_detail,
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


def create_nexus_iq(settings: SharpitSettings) -> VulnerabilityProvider:
    """The provider, or a disabled one that names the first setting that is missing or invalid."""
    base_uri = settings.vulnerabilities_nexus_iq_base_uri or ""
    username = settings.vulnerabilities_nexus_iq_username or ""
    token = settings.vulnerabilities_nexus_iq_token or ""
    reason = _disabled_reason(base_uri, username, token)
    if reason is not None:
        return DisabledProvider(NEXUS_IQ_ID, NEXUS_IQ_NAME, f"{NEXUS_IQ_NAME} scanning {reason}")

    def connect(deadline: ScanDeadline, timeout: float) -> ProviderTransport:
        pair = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        headers = {"Authorization": f"Basic {pair}"}
        # the pair also without its padding, which some encoders leave out
        secrets = (username, token, pair.rstrip("="))
        return ProviderTransport(base_uri, headers, deadline, timeout=timeout, secrets=secrets)

    return NexusIqVulnerabilityProvider(connect)


def _disabled_reason(base_uri: str, username: str, token: str) -> str | None:
    if not base_uri:
        return f"requires {_SETTING}BASE_URI."
    if parse_credentialed_base_uri(base_uri) is None:
        return f"is disabled because {_SETTING}BASE_URI is invalid. {CREDENTIALED_BASE_URI_RULE}"
    if not username or not token:
        return f"requires {_SETTING}USERNAME and {_SETTING}TOKEN."
    if ":" in username:
        return f"is disabled because {_SETTING}USERNAME contains a colon, which ends the user name of a Basic login."
    for name, value in (("USERNAME", username), ("TOKEN", token)):
        if _NOT_A_CREDENTIAL.search(value):
            return f"is disabled because {_SETTING}{name} contains a control character or invalid text."
    return None


class NexusIqVulnerabilityProvider:
    id = NEXUS_IQ_ID
    display_name = NEXUS_IQ_NAME
    enabled = True
    disabled_message = ""
    public_network_default = False

    def __init__(self, connect: Callable[[ScanDeadline, float], ProviderTransport]) -> None:
        self._connect = connect

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deadline = request.deadline if request.deadline is not None else ScanDeadline(request.scan_timeout)
        transport = self._connect(deadline, request.request_timeout)
        components = _query_components(transport, request.candidates)
        if components.note is not None and not components.by_package:
            return failure(NEXUS_IQ_NAME, request, components.note)
        details = _fetch_details(transport, components, request.max_advisories, deadline)
        return _outcome(request, components, details, deadline.check_expired())


def _query_components(transport: ProviderTransport, candidates: Sequence[Package]) -> _Components:
    """BootUI ``queryComponentDetails``: the first batch without a usable answer is the last one."""
    result = _Components()
    what = f"{NEXUS_IQ_NAME} component details query"
    for start in range(0, len(candidates), _COMPONENT_BATCH_SIZE):
        batch = candidates[start : start + _COMPONENT_BATCH_SIZE]
        body = {"components": [{"packageUrl": package_url(package)} for package in batch]}
        # an answer has the credentials replaced, so a package that is named like the user is compared in that form
        asked = [coordinate(transport.clean(package.name), transport.clean(package.version)) for package in batch]
        try:
            answer = transport.send_json("POST", "/api/v2/components/details", body, _MAX_RESPONSE_BYTES, what)
            result.by_package.update(zip(batch, read_components(answer, asked), strict=True))
        except ProviderHttpError as error:
            result.note = failure_text(error, _STATUS_CAUSES)
        except UnexpectedAnswer as error:
            result.note = str(error)
        if result.note is not None:
            result.failed = len(candidates) - start
            break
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
        return failure_text(error, _STATUS_CAUSES)
    return read_detail(answer, reference) or f"{what} did not return the requested advisory."


def _outcome(request: ScanRequest, components: _Components, details: _Details, expired: bool) -> ScanOutcome:
    dependencies: list[ScannedDependency] = []
    for package in request.dependencies:
        component = components.by_package.get(package)
        if component is None:
            dependencies.append(ScannedDependency(package, []))
            continue
        found = [(issue, details.by_reference.get(issue.reference)) for issue in component.issues]
        detailed = component.complete and component.known and all(detail is not None for _issue, detail in found)
        findings = [to_finding(issue, detail) for issue, detail in found]
        dependencies.append(ScannedDependency(package, findings, component.complete, detailed))
    limited = len(set(request.candidates)) < len(set(request.dependencies)) or details.capped
    reasons = _reasons(limited, expired, components, details)
    notes = dict.fromkeys(filter(None, (components.note, details.note)))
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
