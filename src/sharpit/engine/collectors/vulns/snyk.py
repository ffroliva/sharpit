"""Snyk provider (port of BootUI ``SnykVulnerabilityProvider``).

Asks Snyk's REST API for the issues of each installed package. The token is held by closures only, so no attribute or
``repr`` shows it, and the transport replaces it in every text the server sends.

The first refusal of the token (HTTP 401 or 403) or of the request rate (429) ends the scan: no further request is sent.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from threading import Event
from urllib.parse import quote, urlsplit

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider import (
    DisabledProvider,
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_support import (
    UUID,
    failure,
    failure_text,
    limit_reasons,
    partial_message,
    run_workers,
)
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    is_header_value,
    parse_credentialed_base_uri,
)
from sharpit.engine.collectors.vulns.snyk_wire import Page, next_query, package_url, read_page
from sharpit.settings import SharpitSettings

SNYK_ID = "snyk"
SNYK_NAME = "Snyk"
_SETTING = "SHARPIT_VULNERABILITIES_SNYK_"
_FETCH_CONCURRENCY = 8
_MAX_PAGES = 10
_PAGE_SIZE = "1000"
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ACCEPT = "application/vnd.api+json, application/json"
_API_VERSION = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?:~beta)?", re.ASCII)
_WHAT = f"{SNYK_NAME} package issues query"
_REFUSALS = {
    401: f"authentication failed; check {_SETTING}TOKEN, and that {_SETTING}BASE_URI is the address of the region of "
    "the Snyk account, such as https://api.eu.snyk.io/rest",
    403: "access denied; Snyk limits this API to Enterprise plans, and the token needs read access to the organization",
    429: "rate limit exceeded; Snyk documents 180 requests per minute for this API",
}


@dataclass
class _Issues:
    """What Snyk answered about one package; ``cut`` says why not every page was read."""

    findings: dict[str, Finding] = field(default_factory=dict[str, Finding])
    known: bool = False
    complete: bool = True
    cut: str | None = None

    def merge(self, page: Page) -> None:
        for found in page.findings:
            self.findings.setdefault(found.id, found)
        self.known = self.known or page.known
        self.complete = self.complete and page.complete


def _cut_answer(result: _Issues, cut: str, empty: str | None) -> _Issues | str | None:
    result.cut = cut
    return result if result.findings else empty


def create_snyk(settings: SharpitSettings) -> VulnerabilityProvider:
    """The provider, or a disabled one that names the first setting that is missing or invalid."""
    base_uri = parse_credentialed_base_uri(settings.vulnerabilities_snyk_base_uri)
    token = settings.vulnerabilities_snyk_token or ""
    organization, version = settings.vulnerabilities_snyk_org_id or "", settings.vulnerabilities_snyk_api_version
    reason = _disabled_reason(base_uri, token, organization, version)
    if base_uri is None or reason is not None:
        return DisabledProvider(SNYK_ID, SNYK_NAME, f"{SNYK_NAME} scanning {reason}")
    root = base_uri if urlsplit(base_uri).path else f"{base_uri}/rest"

    def connect(deadline: ScanDeadline, timeout: float) -> ProviderTransport:
        headers = {"Authorization": f"token {token}"}
        return ProviderTransport(root, headers, deadline, timeout=timeout, accept=_ACCEPT)

    return SnykVulnerabilityProvider(connect, root, organization, version)


def _disabled_reason(base_uri: str | None, token: str, organization: str, version: str) -> str | None:
    if base_uri is None:
        return f"is disabled because {_SETTING}BASE_URI is invalid. {CREDENTIALED_BASE_URI_RULE}"
    if not token:
        return f"requires {_SETTING}TOKEN. Snyk limits its REST API to Enterprise plans."
    if not is_header_value(token):
        return f"is disabled because {_SETTING}TOKEN contains a character that no HTTP header holds."
    if not UUID.fullmatch(organization):
        return f"requires a valid 36-character UUID in {_SETTING}ORG_ID."
    if not _API_VERSION.fullmatch(version):
        return (
            f"is disabled because {_SETTING}API_VERSION is not a date such as 2026-09-09, with ~beta after it for "
            "a beta version."
        )
    return None


class SnykVulnerabilityProvider:
    id = SNYK_ID
    display_name = SNYK_NAME
    enabled = True
    disabled_message = ""
    public_network_default = False

    def __init__(
        self,
        connect: Callable[[ScanDeadline, float], ProviderTransport],
        base_uri: str,
        organization: str,
        version: str,
    ) -> None:
        self._connect, self._base_uri = connect, base_uri
        self._organization, self._version = organization, version

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deadline = request.active_deadline()
        transport, refused = self._connect(deadline, request.request_timeout), Event()
        calls = [partial(self._query, transport, package, refused) for package in request.candidates]
        answers = run_workers(calls, _FETCH_CONCURRENCY, deadline)
        notes = [answer.cut if isinstance(answer, _Issues) else answer for answer in answers]
        causes = list(dict.fromkeys(filter(None, notes)))
        by_package = {
            package: answer
            for package, answer in zip(request.candidates, answers, strict=True)
            if isinstance(answer, _Issues)
        }
        expired = deadline.check_expired()
        if request.candidates and not by_package:
            unanswered = "the scan deadline was reached." if expired else "no package query was completed."
            return failure(SNYK_NAME, request, " ".join(causes) or unanswered)
        return _outcome(request, by_package, causes, expired)

    def _query(self, transport: ProviderTransport, package: Package, refused: Event) -> _Issues | str | None:
        """BootUI ``queryPackageIssues``: the issues of ``package``, or why there are none.

        The issues of the pages before one that failed are kept, where BootUI drops them."""
        path = f"/orgs/{self._organization}/packages/{quote(package_url(package), safe='')}/issues"
        query = {"version": self._version, "limit": _PAGE_SIZE}
        result, asked = _Issues(), list[dict[str, str]]()
        while len(asked) < _MAX_PAGES:
            page = _read(transport, path, query, package, refused)
            if not isinstance(page, Page):
                return _cut_answer(result, page or f"{_WHAT} was stopped after a refusal.", page)
            result.merge(page)
            if page.next_link is None:
                return result
            asked.append(query)
            following = next_query(page.next_link, self._base_uri, path)
            if following is None or following in asked:
                reason = f"{_WHAT} returned a link to a next page that sharpit does not follow."
                return _cut_answer(result, reason, reason)
            query = following
        result.cut = f"{_WHAT} returned more than {_MAX_PAGES} pages."
        return result


def _read(
    transport: ProviderTransport, path: str, query: dict[str, str], package: Package, refused: Event
) -> Page | str | None:
    """One page, or why there is none; None once another request was refused."""
    if refused.is_set():
        return None
    try:
        answer = transport.get_json(path, query, _MAX_RESPONSE_BYTES, _WHAT)
    except ProviderHttpError as error:
        if error.status in _REFUSALS:
            refused.set()
        return failure_text(error, _REFUSALS)
    return read_page(answer, package) or f"{_WHAT} did not return the issues of the requested package."


def _outcome(request: ScanRequest, by_package: dict[Package, _Issues], causes: list[str], expired: bool) -> ScanOutcome:
    dependencies: list[ScannedDependency] = []
    left, capped = request.max_advisories, False
    for package in request.dependencies:
        found = by_package.get(package)
        if found is None:
            dependencies.append(ScannedDependency(package, []))
            continue
        kept = list(found.findings.values())[:left]
        left -= len(kept)
        omitted = len(kept) < len(found.findings)
        capped = capped or omitted
        read = found.known and found.complete and found.cut is None
        dependencies.append(ScannedDependency(package, kept, read, read and not omitted))
    limited = len(set(request.candidates)) < len(set(request.dependencies)) or capped
    reasons = limit_reasons(limited, expired) + _reasons(list(by_package.values()))
    failed = sum(package not in by_package for package in request.candidates)
    if failed:
        reasons.append(f"{failed} package {'query was' if failed == 1 else 'queries were'} not completed")
    message = " ".join((partial_message(SNYK_NAME, reasons), *causes))
    return ScanOutcome("PARTIAL" if reasons else "SCANNED", message, len(by_package), dependencies)


def _reasons(answers: list[_Issues]) -> list[str]:
    reasons: list[str] = []
    if any(answer.cut is not None for answer in answers):
        reasons.append("some package issue pages were truncated")
    if not all(answer.complete for answer in answers):
        reasons.append("some issues could not be read or are about another package")
    if not all(answer.known for answer in answers):
        reasons.append("some packages were not confirmed by Snyk")
    return reasons
