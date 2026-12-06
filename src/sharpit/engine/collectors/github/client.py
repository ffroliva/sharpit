"""GitHub REST client for the refresh action (port of BootUI ``GitHubApiClient``, transport and call order).

The only ``urllib.request`` / ``http.client`` importer for GitHub (AGENTS.md rule 4), used only by
``POST {api}/github/refresh``, never by a read. Safety, beyond BootUI's own:
- the opener never follows a redirect, so the ``Authorization`` header never reaches another host (BootUI's JDK
  client has redirects ``NEVER``); a 3xx is reported as ``GitHub returned HTTP 3xx for <label>.``;
- the next-page request is rebuilt from the configured API base and a validated selector, never from the ``Link`` URL;
- a transport failure raises nothing out of ``refresh``: it reports ``ERROR`` with a fixed text, never the request.
The opener is injectable for tests and built lazily, like ``vulns/osv.py``.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

from sharpit.engine.capture.correlation import internal
from sharpit.engine.collectors.github import mapping as m
from sharpit.engine.collectors.github.detector import Repository
from sharpit.engine.collectors.github.pagination import AlertPagination, PaginationError
from sharpit.engine.collectors.github.token import Token, safe_timeout
from sharpit.settings import SharpitSettings

USER_AGENT = "sharpit"
GITHUB_API_VERSION = "2022-11-28"
COPILOT_API_VERSION = "2026-03-10"
MAX_BODY_BYTES = 2 * 1024 * 1024  # BootUI BoundedBodyReader.GITHUB_MAX_BYTES
NETWORK_FAILED = "Network request failed or timed out while refreshing GitHub data."
UNEXPECTED_FAILURE = "GitHub refresh failed before it completed."
REFRESH_DEADLINE = 30.0  # seconds for the whole refresh, on top of each read's timeout
PARTIAL = "Some GitHub sections are unavailable."
QUOTA_WARNING = "Optional GitHub calls were skipped because the core API quota is near its safety threshold."
QUOTA_MESSAGE = "GitHub rate limits loaded; live repository calls were skipped to preserve remaining quota."
_QUOTA_COPILOT = "Live repository calls were skipped to preserve remaining quota."
_ORGANIZATION = "Organization"
_MAX_NUMBER_CHARS = 1000
_LONG_MAX = 2**63 - 1
_MAX_NESTING_DEPTH = 500  # Jackson 3 StreamReadConstraints default
_SIGNALS = (
    ("Dependabot alerts", "dependabot/alerts?state=open&per_page=100", True, 2),
    ("Code scanning alerts", "code-scanning/alerts?state=open&per_page=100", False, 1),
    ("Secret scanning alerts", "secret-scanning/alerts?state=open&per_page=100", False, 0),
)


class Opener(Protocol):
    def open(self, fullurl: urllib.request.Request, data: Any = ..., timeout: float | None = ...) -> Any: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None  # urllib then raises HTTPError(3xx): the request is never re-sent anywhere


def no_redirect_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """urllib's opener with its redirect handler replaced by one that never follows."""
    return urllib.request.build_opener(_NoRedirect, *handlers)


class _Failed(Exception):
    """Transport failure or oversized body: the refresh reports ERROR (BootUI's ``IOException``)."""


@dataclass(frozen=True)
class _Response:
    status: int
    json: Any
    headers: Any
    message: str | None

    @property
    def success(self) -> bool:
        return 200 <= self.status < 300 and self.message is None

    def header(self, name: str) -> str | None:
        value = None if self.headers is None else self.headers.get(name)
        return value if isinstance(value, str) else None

    def header_values(self, name: str) -> list[str]:
        return [] if self.headers is None else list(self.headers.get_all(name) or [])


def _now_ms() -> int:
    return int(time.time() * 1000)


def _positive(value: int, fallback: int) -> int:
    return value if value > 0 else fallback


def _credential(token: Token | None, response: _Response | None, scrub: m.Scrub) -> dict[str, Any]:
    if token is None or not token.value.strip():
        return {"source": "unauthenticated", "authenticated": False, "login": None, "scopes": None}
    scopes = response.header("X-OAuth-Scopes") if response is not None else None
    return {
        "source": token.source,
        "authenticated": True,
        "login": None,
        "scopes": scrub(scopes) if scopes is not None and scopes.strip() else None,
    }


def _empty_sections(copilot: dict[str, Any]) -> dict[str, Any]:
    keys = ("quotas", "pullRequests", "workflowRuns", "workflows", "issueBuckets", "issues", "securitySignals")
    return {**{key: [] for key in keys}, "copilotUsage": copilot}


def _report(head: dict[str, Any], sections: dict[str, Any], metrics: list[Any], warnings: list[str]) -> dict[str, Any]:
    """BootUI ``GitHubDashboardReport``, keys in record order."""
    return {
        "available": True,
        "unavailableReason": None,
        "connected": head["connected"],
        "status": head["status"],
        "message": head["message"],
        "refreshedAt": head["refreshedAt"],
        "repository": head["repository"],
        "credential": head["credential"],
        "metrics": metrics,
        "quotas": sections["quotas"],
        "pullRequests": sections["pullRequests"],
        "workflowRuns": sections["workflowRuns"],
        "workflows": sections["workflows"],
        "issueBuckets": sections["issueBuckets"],
        "issues": sections["issues"],
        "securitySignals": sections["securitySignals"],
        "copilotUsage": sections["copilotUsage"],
        "warnings": list(warnings),
    }


def _repository_id(node: Any) -> int | None:
    value = m.field(node, "id")
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= _LONG_MAX:
        return value
    return None


class GitHubApiClient:
    """Implements ``GitHubClientPort``: one bounded, sequential refresh per call, no retry, no redirect."""

    def __init__(
        self,
        settings: SharpitSettings,
        token: Callable[[str, float], Token | None],
        opener: Opener | None = None,
        *,
        scrub: m.Scrub,
    ) -> None:
        self.settings = settings
        self.scrub = scrub
        self._token = token
        self._opener = opener
        self.timeout = safe_timeout(settings.github_request_timeout)
        self.clock: Callable[[], float] = time.monotonic

    def _open(self) -> Opener:
        if self._opener is None:
            self._opener = no_redirect_opener()
        return self._opener

    def refresh(self, repo: Repository) -> dict[str, Any]:
        refreshed_at = _now_ms()
        host = urllib.parse.urlsplit(repo.api_base_uri).hostname
        if host is None or host.lower() not in {h.lower() for h in self.settings.github_allowed_api_hosts}:
            message = (
                f"GitHub API host {host} is not allowed. Add it to SHARPIT_GITHUB_ALLOWED_API_HOSTS to enable refresh."
            )
            head = self.head(repo, refreshed_at, "BLOCKED", message, None)
            head["credential"] = {"source": "not connected", "authenticated": False, "login": None, "scopes": None}
            return _report(head, _empty_sections(m.unavailable_copilot("GitHub API host is not allowed")), [], [])
        deadline = self.clock() + REFRESH_DEADLINE
        token: Token | None = None
        try:
            # read only once the host is allowed (a blocked host never runs gh), within the refresh deadline
            token = self._token(repo.host, min(self.timeout, max(0.1, deadline - self.clock())))
            return _Refresh(self, repo, token, deadline).run(refreshed_at)
        except _Failed:
            return self.error(repo, refreshed_at, token, NETWORK_FAILED)
        except Exception:  # safety net: never a 500, never the exception text (it may hold data)
            return self.error(repo, refreshed_at, token, UNEXPECTED_FAILURE)

    def error(self, repo: Repository, refreshed_at: int, token: Token | None, message: str) -> dict[str, Any]:
        """BootUI ``error``: ``ERROR``, nothing loaded, the fixed message as the only warning."""
        head = self.head(repo, refreshed_at, "ERROR", message, None)
        head["credential"] = _credential(token, None, self.scrub)
        return _report(head, _empty_sections(m.unavailable_copilot(message)), [], [message])

    def head(self, repo: Repository, refreshed_at: int, status: str, message: str | None, node: Any) -> dict[str, Any]:
        connected = status in {"CONNECTED", "PARTIAL", "QUOTA_PROTECTED"}
        return {
            "connected": connected,
            "status": status,
            "message": message,
            "refreshedAt": refreshed_at,
            "repository": m.repository(repo, node, self.scrub),
            "credential": None,
        }

    def send(self, url: str, label: str, api_version: str, token: Token | None, timeout: float) -> _Response:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": api_version,
        }
        if token is not None and token.value.strip():
            headers["Authorization"] = f"Bearer {token.value}"
        if not url.startswith("https://"):  # the detector only builds https API bases; never send a token otherwise
            raise _Failed
        try:
            with internal():
                request = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310 (https checked above)
                with self._open().open(request, timeout=timeout) as response:
                    status = int(getattr(response, "status", 200))
                    response_headers = getattr(response, "headers", None)
                    body = bytes(response.read(MAX_BODY_BYTES + 1))
        except urllib.error.HTTPError as error:  # non-2xx, 3xx included (no redirect handler follows it)
            error.close()
            return _Response(error.code, None, error.headers, f"GitHub returned HTTP {error.code} for {label}.")
        except (OSError, ValueError, http.client.HTTPException):  # URLError, timeouts, IncompleteRead...
            raise _Failed from None  # from None: no traceback carries the request or its header
        if len(body) > MAX_BODY_BYTES:
            raise _Failed
        if not 200 <= status < 300:
            return _Response(status, None, response_headers, f"GitHub returned HTTP {status} for {label}.")
        parsed = _parse(body)
        if parsed is None:
            return _Response(status, None, response_headers, f"GitHub returned invalid JSON for {label}.")
        return _Response(status, parsed, response_headers, None)


def _reject_constant(name: str) -> Any:
    """``NaN``/``Infinity`` are not JSON; BootUI's Jackson rejects them too."""
    raise ValueError(name)


def _parse_number(literal: str) -> int | float:
    """Reject numeric literals with more digits than Jackson's read limit."""
    if sum(character.isdigit() and character.isascii() for character in literal) > _MAX_NUMBER_CHARS:
        raise ValueError("JSON number exceeds the read limit")
    return float(literal) if any(character in literal for character in ".eE") else int(literal)


def _parse_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject property names beyond Jackson's read limit, keeping last-value wins."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if len(key) > 50_000:
            raise ValueError("JSON property name exceeds the read limit")
        result[key] = value
    return result


def _parse(body: bytes) -> dict[str, Any] | list[Any] | None:
    if not body.strip():
        return None
    try:
        parsed: dict[str, Any] | list[Any] | bool | int | float | str | None = json.loads(
            body.decode("utf-8", "replace"),
            parse_constant=_reject_constant,
            parse_int=_parse_number,
            parse_float=_parse_number,
            object_pairs_hook=_parse_object,
        )
    except (ValueError, RecursionError):
        return None
    stack: list[tuple[Any, int]] = []
    if isinstance(parsed, dict | list):
        stack.append((parsed, 1))
    while stack:
        value, depth = stack.pop()
        if depth > _MAX_NESTING_DEPTH:
            return None
        if isinstance(value, dict):
            stack.extend(
                [
                    (cast(Any, child), depth + 1)
                    for child in cast(dict[str, Any], value).values()
                    if isinstance(child, dict | list)
                ]
            )
        else:
            stack.extend(
                [(cast(Any, child), depth + 1) for child in cast(list[Any], value) if isinstance(child, dict | list)]
            )
    return parsed if isinstance(parsed, dict | list) else None


class _Refresh:
    """One refresh: the call budget, the sections filled so far and the warnings (BootUI ``refresh`` locals)."""

    def __init__(self, client: GitHubApiClient, repo: Repository, token: Token | None, deadline: float) -> None:
        self.client = client
        self.deadline = deadline
        self.settings = client.settings
        self.scrub = client.scrub
        self.repo = repo
        self.token = token
        self.remaining = max(1, self.settings.github_max_api_calls)
        self.warnings: list[str] = []
        self.sections = _empty_sections(m.unavailable_copilot(_QUOTA_COPILOT))
        self.repo_path = f"repos/{m.path_segment(repo.owner)}/{m.path_segment(repo.name)}"

    def can_continue(self, reserved_calls: int) -> bool:
        return self.remaining > reserved_calls

    def get(self, path: str, label: str, api_version: str = GITHUB_API_VERSION) -> _Response:
        if self.remaining <= 0:
            return _Response(
                0, None, None, f"Skipped {label} because the configured GitHub API call budget was reached."
            )
        left = self.deadline - self.client.clock()
        if left <= 0:
            return _Response(0, None, None, f"Skipped {label} because the GitHub refresh time limit was reached.")
        self.remaining -= 1
        url = urllib.parse.urljoin(self.repo.api_base_uri, path)
        return self.client.send(url, label, api_version, self.token, min(self.client.timeout, left))

    def run(self, refreshed_at: int) -> dict[str, Any]:
        rate = self.get("rate_limit", "rate limits")
        credential = _credential(self.token, rate, self.scrub)
        if not rate.success:
            head = self.client.head(self.repo, refreshed_at, "ERROR", rate.message, None)
            head["credential"] = credential
            sections = _empty_sections(m.unavailable_copilot("Rate limits could not be loaded"))
            return _report(head, sections, [], self.warnings)
        self.sections["quotas"].extend(m.rate_limit_quotas(rate.json))
        core = m.core_remaining(rate.json)
        if core is not None and core <= max(0, self.settings.github_quota_safety_threshold):
            self.warnings.append(QUOTA_WARNING)
            head = self.client.head(self.repo, refreshed_at, "QUOTA_PROTECTED", QUOTA_MESSAGE, None)
            head["credential"] = credential
            return _report(head, self.sections, m.metrics(None, self.sections, core), self.warnings)
        node = self._load()
        status, message = ("PARTIAL", PARTIAL) if self.warnings else ("CONNECTED", None)
        head = self.client.head(self.repo, refreshed_at, status, message, node)
        head["credential"] = credential
        return _report(head, self.sections, m.metrics(node, self.sections, core), self.warnings)

    def _load(self) -> Any:
        repo = self.get(self.repo_path, "repository metadata")
        node = repo.json if repo.success else None
        if not repo.success:
            self.warnings.append(repo.message or "")
        s, rp, scrub = self.sections, self.repo_path, self.scrub
        pulls = self._json(
            f"{rp}/pulls?state=open&per_page={_positive(self.settings.github_max_pull_requests, 10)}", "pull requests"
        )
        if pulls is not _MISSING:
            s["pullRequests"] = m.pull_requests(pulls, scrub)
        found = self._json(
            f"{rp}/issues?state=open&per_page={_positive(self.settings.github_max_issues, 25)}", "issues"
        )
        if found is not _MISSING:
            s["issueBuckets"], s["issues"] = m.issue_buckets(found), m.issues(found, scrub)
        runs = self._json(
            f"{rp}/actions/runs?per_page={_positive(self.settings.github_max_workflow_runs, 20)}", "workflow runs"
        )
        if runs is not _MISSING:
            s["workflowRuns"] = m.workflow_runs(runs, scrub)
        flows = self._json(f"{rp}/actions/workflows?per_page=100", "workflows")
        if flows is not _MISSING:
            s["workflows"] = m.workflows(flows, self.repo.html_url, s["workflowRuns"], scrub)
        repository_id = _repository_id(node)
        # Cache, artifacts and billing always attempt a call; Copilot does so only for organizations.
        later_section_calls = 3 + (1 if self._owner_is_organization(node) else 0)
        for label, relative, with_alerts, signal_offset in _SIGNALS:
            signal, warning = _AlertSection(
                self,
                label,
                relative,
                with_alerts=with_alerts,
                reserved_calls=later_section_calls + signal_offset,
                repository_id=repository_id,
            ).collect()
            s["securitySignals"].append(signal)
            if warning is not None:
                self.warnings.append(warning)
        self._repo_quota(
            "actions-cache", "Actions cache", "actions/cache/usage", ("Storage", "active_caches_size_in_bytes")
        )
        self._repo_quota(
            "actions-artifacts", "Actions artifacts", "actions/artifacts?per_page=1", ("Count", "total_count")
        )
        self._billing(node)
        s["copilotUsage"] = self._copilot(node)
        return node

    def _json(self, path: str, label: str) -> Any:
        """The body on success; otherwise the warning is recorded and ``_MISSING`` returned."""
        response = self.get(path, label)
        if response.success:
            return response.json
        self.warnings.append(response.message or "")
        return _MISSING

    def _repo_quota(self, key: str, label: str, relative: str, shape: tuple[str, str]) -> None:
        response = self.get(f"{self.repo_path}/{relative}", label)
        if not response.success:
            self.sections["quotas"].append(m.unavailable_quota(key, label, "repository", response.message))
            return
        category, field = shape
        used = m.nullable(m.as_long(response.json, field, -1))
        self.sections["quotas"].append(m.quota(key, label, category, "repository", (None, used, None)))

    def _owner_is_organization(self, node: Any) -> bool:
        return m.text(m.field(node, "owner"), "type") == _ORGANIZATION

    def _billing(self, node: Any) -> None:
        kind = "orgs" if self._owner_is_organization(node) else "users"
        response = self.get(
            f"{kind}/{m.path_segment(self.repo.owner)}/settings/billing/actions", "Actions billing quota"
        )
        if not response.success:
            self.sections["quotas"].append(
                m.unavailable_quota("actions-minutes", "Actions minutes", "owner", response.message)
            )
            return
        limit = m.as_long(response.json, "included_minutes", -1)
        used = m.as_long(response.json, "total_minutes_used", -1)
        remaining = max(0, limit - used) if limit >= 0 and used >= 0 else None
        row = m.quota(
            "actions-minutes", "Actions minutes", "Billing", "owner", (m.nullable(limit), m.nullable(used), remaining)
        )
        row["percentUsed"] = m.percent(used, limit)
        self.sections["quotas"].append(row)

    def _copilot(self, node: Any) -> dict[str, Any]:
        if not self._owner_is_organization(node):
            return m.unavailable_copilot("Copilot organization metrics are only available for organization owners.")
        path = f"orgs/{m.path_segment(self.repo.owner)}/copilot/metrics/reports/organization-28-day/latest"
        response = self.get(path, "Copilot usage metrics", COPILOT_API_VERSION)
        if response.status == 204:
            summary = "No Copilot usage report data was returned for this organization."
            return m.copilot_usage("NO_DATA", summary, scope="organization", links=0)
        if not response.success:
            return m.unavailable_copilot(response.message)
        links = m.field(response.json, "download_links")
        return m.copilot_usage(
            "AVAILABLE",
            "Latest 28-day Copilot usage report is available.",
            scope="organization",
            start=self.scrub(m.text(response.json, "report_start_day")),
            end=self.scrub(m.text(response.json, "report_end_day")),
            links=len(m.items(links)),
        )


class _AlertSection:
    """Paginated alert traversal for one security signal, bounded by baseline call reservation."""

    def __init__(
        self,
        refresh: _Refresh,
        label: str,
        relative: str,
        *,
        with_alerts: bool,
        reserved_calls: int,
        repository_id: int | None,
    ) -> None:
        self._refresh = refresh
        self._label = label
        self._with_alerts = with_alerts
        self._reserved_calls = reserved_calls
        self._start_path = f"{refresh.repo_path}/{relative}"
        self._pagination = AlertPagination(refresh.repo.api_base_uri, self._start_path, repository_id)
        self._alert_cap = _positive(refresh.settings.github_max_security_alerts, 50)

    def collect(self) -> tuple[dict[str, Any], str | None]:
        alerts: list[dict[str, Any]] = []
        observed_page = False
        reason: str | None = None
        next_path: str | None = self._start_path
        while next_path is not None:
            if observed_page and not self._refresh.can_continue(self._reserved_calls):
                reason = (
                    f"The GitHub alert traversal budget cannot cover another {self._label} "
                    "page while preserving pending baseline requests."
                )
                break
            response, reason = self._fetch_page(next_path)
            if response is None:
                break
            observed_page, next_path, reason = self._accept_and_advance(response, alerts, observed_page)
            if reason is not None:
                break
        if reason is None:
            return m.signal(self._label, self._pagination.count, None, alerts), None
        if observed_page:
            reason += f" At least {self._pagination.count} alerts were observed; the total is unknown."
        return m.signal(self._label, None, reason, alerts), reason

    def _fetch_page(self, path: str) -> tuple[_Response | None, str | None]:
        try:
            response = self._refresh.get(path, self._label)
        except _Failed:
            return None, f"GitHub request failed, timed out, or exceeded the response-size limit for {self._label}."
        if not response.success:
            return None, response.message or ""
        if not isinstance(response.json, list):
            return None, f"GitHub returned an invalid alert response for {self._label}."
        return response, None

    def _accept_and_advance(
        self, response: _Response, alerts: list[dict[str, Any]], observed_page: bool
    ) -> tuple[bool, str | None, str | None]:
        page = cast(list[Any], response.json)
        try:
            page_text = json.dumps(page, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, RecursionError):
            return observed_page, None, f"GitHub returned an invalid alert response for {self._label}."
        try:
            self._pagination.accept_page(len(page), page_text)
        except PaginationError as error:
            return observed_page, None, f"{error} Section: {self._label}."
        if self._with_alerts:
            remaining = max(0, self._alert_cap - len(alerts))
            if remaining > 0:
                alerts.extend(m.dependabot_alerts(page, remaining, self._refresh.scrub))
        try:
            return True, self._pagination.next_path(response.header_values("Link")), None
        except PaginationError as error:
            return True, None, f"{error} Section: {self._label}."


_MISSING = object()
