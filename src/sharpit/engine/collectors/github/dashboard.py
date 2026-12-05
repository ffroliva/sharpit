"""Local dashboard state for the GitHub panel."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, cast

from sharpit.engine.collectors.github.detector import (
    NO_ORIGIN,
    NO_REPOSITORY,
    NO_UPSTREAM,
    Remotes,
    Repository,
    detect_remotes,
)
from sharpit.engine.collectors.github.selection import validate_expected_target, validate_remote
from sharpit.settings import SharpitSettings

_READY_MESSAGE = "Click Connect to load live GitHub metrics and quota state."
_DISABLED_MESSAGE = "GitHub API calls are disabled. Set SHARPIT_GITHUB_API_ENABLED=true to allow the refresh action."
_MISMATCH_MESSAGE = "The configured GitHub repository changed after page permission was granted."
_COPILOT_DOCS = "https://docs.github.com/en/rest/copilot/copilot-usage-metrics"


class GitHubClientPort(Protocol):
    def refresh(self, repo: Repository) -> dict[str, Any]: ...


class GitHubDashboard:
    def __init__(
        self,
        start: Callable[[], Path],
        settings: SharpitSettings,
        client: GitHubClientPort | None = None,
    ) -> None:
        self._start = start
        self._settings = settings
        self._client = client
        self._reports: dict[str, dict[str, Any] | None] = {"origin": None, "upstream": None}

    def dashboard(self, remote: str = "origin") -> dict[str, Any]:
        validate_remote(remote)
        remotes, context, repository = self._detect(remote)
        if repository is None:
            return _with_context(self._unavailable(_unavailable_reason(remote, remotes)), context)
        return self._dashboard_for_repository(remote, repository, context)

    def refresh(
        self,
        remote: str = "origin",
        expected_host: str | None = None,
        expected_repository: str | None = None,
    ) -> dict[str, Any]:
        validate_remote(remote)
        validate_expected_target(expected_host, expected_repository)
        remotes, context, repository = self._detect(remote)
        if repository is None:
            return _with_context(self._unavailable(_unavailable_reason(remote, remotes)), context)
        if expected_host is not None and (
            expected_host != repository.host or expected_repository != repository.full_name
        ):
            return self._mismatch_report(repository, context)
        if not self._settings.github_api_enabled:
            return self._disabled_report(remote, repository, context)
        if self._client is None:
            return self._dashboard_for_repository(remote, repository, context)
        report = _with_context(self._client.refresh(repository), context)
        if report.get("status") != "ERROR":
            self._reports[remote] = copy.deepcopy(report)
        return report

    def _detect(self, remote: str) -> tuple[Remotes, dict[str, Any], Repository | None]:
        remotes = detect_remotes(self._start(), frozenset(self._settings.github_allowed_api_hosts))
        context = _context(remote, remotes)
        repository = remotes.upstream if remote == "upstream" else remotes.origin
        return remotes, context, repository

    def _dashboard_for_repository(self, remote: str, repository: Repository, context: dict[str, Any]) -> dict[str, Any]:
        cached = self._reports[remote]
        if cached is not None and _matches_cached_repository(cached, repository):
            return _with_context(cached, context)
        return _with_context(self._ready(repository, _READY_MESSAGE), context)

    def _mismatch_report(self, repository: Repository, context: dict[str, Any]) -> dict[str, Any]:
        report = self._ready(repository, _MISMATCH_MESSAGE) | {
            "status": "ERROR",
            "refreshedAt": int(time.time() * 1000),
        }
        return _with_context(report, context)

    def _disabled_report(self, remote: str, repository: Repository, context: dict[str, Any]) -> dict[str, Any]:
        report = self._ready(repository, _DISABLED_MESSAGE) | {
            "status": "DISABLED",
            "refreshedAt": int(time.time() * 1000),
        }
        decorated = _with_context(report, context)
        self._reports[remote] = copy.deepcopy(decorated)
        return decorated

    @staticmethod
    def _unavailable(reason: str) -> dict[str, Any]:
        return _report(False, reason, "UNAVAILABLE", reason, None, "none", "No GitHub repository is available")

    @staticmethod
    def _ready(repo: Repository, message: str) -> dict[str, Any]:
        repository = {
            "owner": repo.owner,
            "name": repo.name,
            "fullName": repo.full_name,
            "host": repo.host,
            "apiBaseUrl": repo.api_base_uri,
            "htmlUrl": repo.html_url,
            "defaultBranch": None,
            "localBranch": repo.local_branch,
            "upstreamBranch": repo.upstream_branch,
            "visibility": None,
            "privateRepository": None,
            "fork": None,
            "archived": None,
            "pushedAt": None,
            "stars": None,
            "forks": None,
            "watchers": None,
            "openIssues": None,
            "latestRelease": None,
        }
        copilot_reason = "Connect to GitHub to probe Copilot usage reports"
        return _report(True, None, "READY", message, repository, "not connected", copilot_reason)


def _matches_cached_repository(cached: dict[str, Any], repository: Repository) -> bool:
    cached_repo: object = cached.get("repository")
    if not isinstance(cached_repo, dict):
        return False
    repo_dict = cast(dict[str, Any], cached_repo)
    return repo_dict.get("fullName") == repository.full_name and repo_dict.get("apiBaseUrl") == repository.api_base_uri


def _unavailable_reason(remote: str, remotes: Remotes) -> str:
    if remote == "upstream":
        return NO_UPSTREAM
    if remotes.origin_unavailable_reason is not None:
        return remotes.origin_unavailable_reason
    return NO_REPOSITORY if remotes.upstream_unavailable_reason == NO_REPOSITORY else NO_ORIGIN


def _remote_dto(name: str, repo: Repository | None) -> dict[str, Any] | None:
    if repo is None:
        return None
    return {
        "name": name,
        "fullName": repo.full_name,
        "host": repo.host,
        "htmlUrl": repo.html_url,
    }


def _context(remote: str, remotes: Remotes) -> dict[str, Any]:
    return {
        "selectedRemote": remote,
        "origin": _remote_dto("origin", remotes.origin),
        "upstream": _remote_dto("upstream", remotes.upstream),
        "upstreamUnavailableReason": remotes.upstream_unavailable_reason,
    }


def _with_context(report: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    # Always copy so a returned dict never aliases cached state, and place repositoryContext last.
    decorated = {k: copy.deepcopy(v) for k, v in report.items() if k != "repositoryContext"}
    decorated["repositoryContext"] = copy.deepcopy(context)
    return decorated


def _report(
    available: bool,
    reason: str | None,
    status: str,
    message: str,
    repository: dict[str, Any] | None,
    credential_source: str,
    copilot_reason: str,
) -> dict[str, Any]:
    """BootUI's ``GitHubDashboardReport`` before any refresh (``GitHubDashboardService.java:86-160``)."""
    return {
        "available": available,
        "unavailableReason": reason,
        "connected": False,
        "status": status,
        "message": message,
        "refreshedAt": None,
        "repository": repository,
        "credential": {"source": credential_source, "authenticated": False, "login": None, "scopes": None},
        "metrics": [],
        "quotas": [],
        "pullRequests": [],
        "workflowRuns": [],
        "workflows": [],
        "issueBuckets": [],
        "issues": [],
        "securitySignals": [],
        "copilotUsage": {
            "status": "UNAVAILABLE",
            "scope": None,
            "summary": "Copilot usage report unavailable",
            "reportStartDay": None,
            "reportEndDay": None,
            "downloadLinkCount": None,
            "documentationUrl": _COPILOT_DOCS,
            "unavailableReason": copilot_reason,
        },
        "warnings": [],
    }
