"""``GitHubDashboard.refresh`` (BootUI ``GitHubDashboardService.refresh``, W7 Task G2)."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.collectors.github import client as client_module
from sharpit.engine.collectors.github import dashboard as dashboard_module
from sharpit.engine.collectors.github import detector as detector_module
from sharpit.engine.collectors.github.client import GitHubApiClient
from sharpit.engine.collectors.github.dashboard import GitHubDashboard
from sharpit.engine.collectors.github.detector import Repository
from sharpit.settings import SharpitSettings


def _project(root: Path, remote: str, *, upstream: str | None = None) -> Path:
    git = root / ".git"
    git.mkdir(parents=True, exist_ok=True)
    lines = [f'[remote "origin"]\n url = {remote}\n']
    if upstream is not None:
        lines.append(f'[remote "upstream"]\n url = {upstream}\n')
    lines.append('[branch "main"]\n merge = refs/heads/main\n')
    (git / "config").write_text("".join(lines), encoding="utf-8")
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


class CountingClient:
    def __init__(self, status: str = "CONNECTED") -> None:
        self.status = status
        self.calls = 0
        self.hosts: list[str] = []
        self.repos: list[Repository] = []
        self.fork: bool | None = False
        self.extra_keys: dict[str, Any] = {}

    def refresh(self, repo: Repository) -> dict[str, Any]:
        self.calls += 1
        self.hosts.append(repo.host)
        self.repos.append(repo)
        payload: dict[str, Any] = {
            **self.extra_keys,
            "status": self.status,
            "connected": self.status != "ERROR",
            "refreshedAt": 1234567890,
            "repository": {
                "fullName": repo.full_name,
                "host": repo.host,
                "apiBaseUrl": repo.api_base_uri,
                "fork": self.fork,
            },
        }
        return payload


def test_refresh_uses_client_and_caches_report_for_subsequent_reads(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.refreshUsesClientAndCachesReportForSubsequentReads
    root = _project(tmp_path, "git@github.com:jdubois/boot-ui.git")
    client = CountingClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(), client)
    refreshed = service.refresh()
    cached = service.dashboard()
    assert client.calls == 1
    assert refreshed["status"] == "CONNECTED"
    assert cached == refreshed


def test_refresh_does_not_call_github_when_api_refresh_is_disabled(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.refreshDoesNotCallGitHubWhenApiRefreshIsDisabled
    root = _project(tmp_path, "https://github.com/jdubois/boot-ui.git")
    client = CountingClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(github_api_enabled=False), client)
    report = service.refresh()
    assert report["status"] == "DISABLED"
    assert client.calls == 0
    assert report["message"] == (
        "GitHub API calls are disabled. Set SHARPIT_GITHUB_API_ENABLED=true to allow the refresh action."
    )
    assert isinstance(report["refreshedAt"], int)
    assert report["connected"] is False
    assert service.dashboard() == report


def test_refresh_error_report_is_not_cached(tmp_path: Path) -> None:
    root = _project(tmp_path, "https://github.com/jdubois/boot-ui.git")
    service = GitHubDashboard(lambda: root, SharpitSettings(), CountingClient("ERROR"))
    assert service.refresh()["status"] == "ERROR"
    assert service.dashboard()["status"] == "READY"


def test_refresh_outside_a_repository_never_calls_the_client(tmp_path: Path) -> None:
    client = CountingClient()
    report = GitHubDashboard(lambda: tmp_path, SharpitSettings(), client).refresh()
    assert report["status"] == "UNAVAILABLE"
    assert client.calls == 0


def test_upstream_is_an_explicit_host_bound_selection_with_independent_caches(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.upstreamIsAnExplicitHostBoundSelectionWithIndependentCaches
    root = _project(
        tmp_path,
        "https://github.com/fork/service.git",
        upstream="https://ghe.example.com/team/service.git",
    )
    client = CountingClient()
    client.fork = True
    service = GitHubDashboard(lambda: root, SharpitSettings(github_allowed_api_hosts=("ghe.example.com",)), client)

    default_report = service.dashboard()
    assert "repositoryContext" in default_report
    assert default_report["repositoryContext"]["selectedRemote"] == "origin"
    upstream_ready = service.dashboard("upstream")
    assert upstream_ready["repository"] is not None
    assert upstream_ready["repository"]["host"] == "ghe.example.com"
    assert client.calls == 0

    origin = service.refresh()
    assert origin["repository"]["fork"] is True
    client.fork = False
    upstream = service.refresh("upstream")
    assert upstream["repository"]["fork"] is False
    assert "repositoryContext" in upstream
    assert upstream["repositoryContext"]["selectedRemote"] == "upstream"
    assert client.hosts == ["github.com", "ghe.example.com"]
    assert service.dashboard() == origin
    assert service.dashboard("upstream") == upstream

    client.status = "ERROR"
    assert service.refresh("upstream")["status"] == "ERROR"
    assert service.dashboard("upstream") == upstream
    assert service.dashboard() == origin


def test_changing_only_the_remote_host_invalidates_the_selected_cache(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.changingOnlyTheRemoteHostInvalidatesTheSelectedCache
    root = _project(tmp_path, "https://github.com/team/service.git")
    client = CountingClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(github_allowed_api_hosts=("ghe.example.com",)), client)
    service.refresh()
    (root / ".git" / "config").write_text('[remote "origin"]\n url = https://ghe.example.com/team/service.git\n')

    report = service.dashboard()
    assert report["status"] == "READY"
    assert report["repository"]["host"] == "ghe.example.com"
    assert report["repository"]["fork"] is None
    assert client.calls == 1


def test_enterprise_and_github_com_with_same_full_name_do_not_collide_in_cache(tmp_path: Path) -> None:
    root = _project(tmp_path, "https://ghe.example.com/team/service.git")
    client = CountingClient()
    settings = SharpitSettings(github_allowed_api_hosts=("api.github.com", "ghe.example.com"))
    service = GitHubDashboard(lambda: root, settings, client)
    service.refresh()
    (root / ".git" / "config").write_text('[remote "origin"]\n url = https://github.com/team/service.git\n')

    report = service.dashboard()
    assert report["status"] == "READY"
    assert report["repository"]["apiBaseUrl"] == "https://api.github.com/"
    assert client.calls == 1


def test_refresh_rejects_a_changed_repository_identity_before_calling_the_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ported: GitHubDashboardServiceTests.refreshRejectsAChangedRepositoryIdentityBeforeCallingTheClient
    root = _project(
        tmp_path,
        "https://github.com/team/service.git",
        upstream="https://ghe.example.com/team/service.git",
    )
    client = CountingClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(github_allowed_api_hosts=("ghe.example.com",)), client)
    origin_cached = service.refresh("origin")
    upstream_cached = service.refresh("upstream")
    calls_before = client.calls

    (root / ".git" / "config").write_text(
        '[remote "origin"]\n url = https://github.com/other/service.git\n'
        '[remote "upstream"]\n url = https://ghe.example.com/team/service.git\n',
        encoding="utf-8",
    )

    report = service.refresh("origin", "github.com", "team/service")
    assert report["status"] == "ERROR"
    assert report["available"] is True
    assert report["unavailableReason"] is None
    assert report["connected"] is False
    assert isinstance(report["refreshedAt"], int)
    assert report["repository"]["fullName"] == "other/service"
    assert report["message"] == "The configured GitHub repository changed after page permission was granted."
    assert report["credential"] == {"source": "not connected", "authenticated": False, "login": None, "scopes": None}
    assert report["copilotUsage"]["unavailableReason"] == "Connect to GitHub to probe Copilot usage reports"
    assert report["warnings"] == []
    assert "repositoryContext" in report
    assert list(report)[-1] == "repositoryContext"
    assert client.calls == calls_before

    # Mismatch must not cache over origin or upstream slots.
    (root / ".git" / "config").write_text(
        '[remote "origin"]\n url = https://github.com/team/service.git\n'
        '[remote "upstream"]\n url = https://ghe.example.com/team/service.git\n',
        encoding="utf-8",
    )
    assert service.dashboard("origin") == origin_cached
    assert service.dashboard("upstream") == upstream_cached

    # Spy test with real GitHubApiClient: mismatch makes 0 token, 0 gh subprocess, and 0 opener calls.
    token_calls = 0
    popen_calls = 0
    opener_calls = 0

    def spy_token(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal token_calls
        token_calls += 1
        return None

    def spy_popen(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal popen_calls
        popen_calls += 1
        raise AssertionError("subprocess called")

    def spy_opener() -> Any:
        nonlocal opener_calls
        opener_calls += 1
        raise AssertionError("opener called")

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(client_module, "no_redirect_opener", spy_opener)
    api_client = GitHubApiClient(SharpitSettings(), spy_token, scrub=lambda text: text)
    spy_service = GitHubDashboard(lambda: root, SharpitSettings(), api_client)
    mismatch = spy_service.refresh("origin", "github.com", "wrong/repo")
    assert mismatch["status"] == "ERROR"
    assert mismatch["message"] == "The configured GitHub repository changed after page permission was granted."
    assert token_calls == 0
    assert popen_calls == 0
    assert opener_calls == 0


@pytest.mark.parametrize(
    ("api_enabled", "use_client"),
    [(False, True), (True, False), (False, False)],
    ids=["api-disabled-client-present", "api-enabled-client-none", "api-disabled-client-none"],
)
def test_identity_mismatch_precedes_api_disabled_and_missing_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_enabled: bool, use_client: bool
) -> None:
    root = _project(tmp_path, "https://github.com/other/service.git")
    token_calls = 0

    class CountingTokenClient:
        calls = 0

        def refresh(self, _repo: Repository) -> dict[str, Any]:
            nonlocal token_calls
            self.calls += 1
            token_calls += 1
            return {}

    client = CountingTokenClient() if use_client else None
    settings = SharpitSettings(github_api_enabled=api_enabled)
    service = GitHubDashboard(lambda: root, settings, client)
    service._reports["origin"] = {"status": "CONNECTED", "repository": {"fullName": "cached/origin"}}
    service._reports["upstream"] = {"status": "CONNECTED", "repository": {"fullName": "cached/upstream"}}
    before = copy.deepcopy(service._reports)
    report = service.refresh("origin", "github.com", "team/service")
    assert report["status"] == "ERROR"
    assert report["message"] == "The configured GitHub repository changed after page permission was granted."
    assert (client.calls if client is not None else 0) == 0
    assert token_calls == 0
    assert service._reports == before


def test_client_none_refresh_passes_selected_remote(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        "https://github.com/fork/service.git",
        upstream="https://ghe.example.com/team/service.git",
    )
    settings = SharpitSettings(github_allowed_api_hosts=("ghe.example.com",))
    report = GitHubDashboard(lambda: root, settings, client=None).refresh("upstream")
    assert report["status"] == "READY"
    assert report["repository"]["host"] == "ghe.example.com"
    assert report["repository"]["fullName"] == "team/service"
    assert "repositoryContext" in report
    assert report["repositoryContext"]["selectedRemote"] == "upstream"


def test_missing_upstream_with_expected_target_is_unavailable_not_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ported: GitHubResourceTest.missingUpstreamIsUnknownAndNeverFallsBackToOrigin
    root = _project(tmp_path, "https://github.com/fork/service.git")
    token_calls = 0

    def spy_token(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal token_calls
        token_calls += 1
        return None

    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess called"))
    )
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: (_ for _ in ()).throw(AssertionError("opener")))
    api_client = GitHubApiClient(SharpitSettings(), spy_token, scrub=lambda text: text)
    spy_service = GitHubDashboard(lambda: root, SharpitSettings(), api_client)

    report = spy_service.refresh("upstream", "github.com", "fork/service")
    assert report["status"] == "UNAVAILABLE"
    assert report["unavailableReason"] == (
        "No valid, allowed GitHub upstream remote was detected; upstream context is unknown."
    )
    assert report["repository"] is None
    assert "repositoryContext" in report
    assert report["repositoryContext"]["upstream"] is None
    assert "unknown" in (report["repositoryContext"]["upstreamUnavailableReason"] or "")
    assert spy_service.dashboard()["repository"]["fullName"] == "fork/service"
    assert token_calls == 0


def test_disabled_and_blocked_reports_are_cached_in_the_selected_slot_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(
        tmp_path,
        "https://github.com/fork/service.git",
        upstream="https://ghe.example.com/team/service.git",
    )
    token_calls = 0

    def spy_token(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal token_calls
        token_calls += 1
        return None

    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess called"))
    )
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: (_ for _ in ()).throw(AssertionError("opener")))
    disabled_settings = SharpitSettings(github_api_enabled=False, github_allowed_api_hosts=("ghe.example.com",))
    disabled_service = GitHubDashboard(
        lambda: root, disabled_settings, GitHubApiClient(disabled_settings, spy_token, scrub=lambda text: text)
    )

    disabled_upstream = disabled_service.refresh("upstream")
    assert disabled_upstream["status"] == "DISABLED"
    assert disabled_service.dashboard("upstream") == disabled_upstream
    assert disabled_service.dashboard("origin")["status"] == "READY"
    assert token_calls == 0

    # BLOCKED when host is not in github_allowed_api_hosts (ssh.github.com maps to api.github.com; omit it from allowed)
    blocked_root = _project(tmp_path / "blocked", "https://github.com/fork/service.git")
    blocked_settings = SharpitSettings(github_api_enabled=True, github_allowed_api_hosts=())
    blocked_service = GitHubDashboard(
        lambda: blocked_root, blocked_settings, GitHubApiClient(blocked_settings, spy_token, scrub=lambda text: text)
    )
    blocked = blocked_service.refresh("origin")
    assert blocked["status"] == "BLOCKED"
    assert blocked_service.dashboard("origin") == blocked
    assert token_calls == 0


def test_refresh_calls_the_client_when_the_expected_repository_identity_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ported: GitHubDashboardServiceTests.refreshCallsTheClientWhenTheExpectedRepositoryIdentityMatches
    root = _project(
        tmp_path,
        "https://github.com/team/service.git",
        upstream="https://ghe.example.com/team/upstream.git",
    )
    client = CountingClient()
    detect_calls = 0
    real_detect = detector_module.detect_remotes

    def counting_detect(start: Path, allowed_hosts: frozenset[str]) -> detector_module.Remotes:
        nonlocal detect_calls
        detect_calls += 1
        return real_detect(start, allowed_hosts)

    monkeypatch.setattr(dashboard_module, "detect_remotes", counting_detect, raising=False)
    service = GitHubDashboard(lambda: root, SharpitSettings(github_allowed_api_hosts=("ghe.example.com",)), client)

    origin_report = service.refresh("origin", "github.com", "team/service")
    assert origin_report["status"] == "CONNECTED"
    assert detect_calls == 1
    assert client.calls == 1
    assert client.hosts == ["github.com"]

    upstream_report = service.refresh("upstream", "ghe.example.com", "team/upstream")
    assert upstream_report["status"] == "CONNECTED"
    assert detect_calls == 2
    assert client.calls == 2
    assert client.hosts == ["github.com", "ghe.example.com"]
    assert client.repos[1].host == "ghe.example.com"
    assert client.repos[1].full_name == "team/upstream"

    # Host comparison is case-sensitive against repository.host, and matches ssh.github.com for SSH URLs.
    ssh_root = _project(tmp_path / "ssh", "ssh://git@ssh.github.com:443/team/service.git")
    ssh_client = CountingClient()
    ssh_service = GitHubDashboard(lambda: ssh_root, SharpitSettings(), ssh_client)
    assert ssh_service.refresh("origin", "GitHub.com", "team/service")["status"] == "ERROR"
    assert ssh_client.calls == 0
    assert ssh_service.refresh("origin", "ssh.github.com", "team/service")["status"] == "CONNECTED"
    assert ssh_client.calls == 1


def test_missing_or_invalid_selection_cannot_fall_back_to_origin_or_call_the_client(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.missingOrInvalidSelectionCannotFallBackToOriginOrCallTheClient
    root = _project(tmp_path, "https://github.com/fork/service.git")
    client = CountingClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(), client)

    unavailable = service.refresh("upstream")
    assert unavailable["status"] == "UNAVAILABLE"
    dash_upstream = service.dashboard("upstream")
    assert "repositoryContext" in dash_upstream
    assert "unknown" in (dash_upstream["repositoryContext"]["upstreamUnavailableReason"] or "")

    with pytest.raises(ValueError, match="GitHub remote must be origin or upstream"):
        service.refresh("https://github.com/other/repo")
    with pytest.raises(ValueError, match="GitHub remote must be origin or upstream"):
        service.dashboard("other")
    assert client.calls == 0


@pytest.mark.parametrize(
    "case",
    [
        "unavailable",
        "ready",
        "cached",
        "disabled",
        "mismatch",
        "client-connected",
        "client-error",
        "client-preexisting-key",
    ],
)
def test_repository_context_is_the_last_key_on_every_path(tmp_path: Path, case: str) -> None:
    root = _project(tmp_path, "https://github.com/team/service.git")
    client = CountingClient()
    if case == "unavailable":
        report = GitHubDashboard(lambda: tmp_path / "empty", SharpitSettings(), client).dashboard()
    elif case == "ready":
        report = GitHubDashboard(lambda: root, SharpitSettings(), client).dashboard()
    elif case == "cached":
        service = GitHubDashboard(lambda: root, SharpitSettings(), client)
        service.refresh()
        # Recomputed from current detection: add an upstream after caching origin.
        (root / ".git" / "config").write_text(
            '[remote "origin"]\n url = https://github.com/team/service.git\n'
            '[remote "upstream"]\n url = https://github.com/other/service.git\n',
            encoding="utf-8",
        )
        report = service.dashboard()
        assert "repositoryContext" in report
        assert report["repositoryContext"]["upstream"] == {
            "name": "upstream",
            "fullName": "other/service",
            "host": "github.com",
            "htmlUrl": "https://github.com/other/service",
        }
    elif case == "disabled":
        report = GitHubDashboard(lambda: root, SharpitSettings(github_api_enabled=False), client).refresh()
    elif case == "mismatch":
        report = GitHubDashboard(lambda: root, SharpitSettings(), client).refresh("origin", "github.com", "other/repo")
    elif case == "client-connected":
        report = GitHubDashboard(lambda: root, SharpitSettings(), client).refresh()
    elif case == "client-error":
        client.status = "ERROR"
        report = GitHubDashboard(lambda: root, SharpitSettings(), client).refresh()
    else:
        client.extra_keys = {"repositoryContext": {"selectedRemote": "stale"}}
        report = GitHubDashboard(lambda: root, SharpitSettings(), client).refresh()

    assert "repositoryContext" in report
    assert list(report)[-1] == "repositoryContext"
    ctx = report["repositoryContext"]
    assert list(ctx.keys()) == ["selectedRemote", "origin", "upstream", "upstreamUnavailableReason"]
    if ctx["origin"] is not None:
        assert list(ctx["origin"].keys()) == ["name", "fullName", "host", "htmlUrl"]


def test_with_context_never_mutates_cached_or_client_report(tmp_path: Path) -> None:
    root = _project(tmp_path, "https://github.com/team/service.git")

    class PreKeyClient(CountingClient):
        def __init__(self) -> None:
            super().__init__()
            self.last_raw: dict[str, Any] = {}

        def refresh(self, repo: Repository) -> dict[str, Any]:
            self.last_raw = {"repositoryContext": {"stale": True}, **super().refresh(repo)}
            return self.last_raw

    client = PreKeyClient()
    service = GitHubDashboard(lambda: root, SharpitSettings(), client)
    refreshed = service.refresh()
    snapshot = copy.deepcopy(refreshed)

    assert list(client.last_raw)[0] == "repositoryContext"
    assert client.last_raw["repositoryContext"] == {"stale": True}
    assert list(refreshed)[-1] == "repositoryContext"

    refreshed["status"] = "MUTATED"
    refreshed["repository"]["fullName"] = "mutated/repo"
    refreshed["repositoryContext"]["selectedRemote"] = "mutated"

    cached = service.dashboard()
    assert cached == snapshot
    cached["repository"]["fullName"] = "mutated-again/repo"
    assert service.dashboard() == snapshot


def test_upstream_dashboard_outside_git_repository_reason_comes_from_single_detect_remotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    detect_calls = 0
    real_detect = detector_module.detect_remotes

    def counting_detect(start: Path, allowed_hosts: frozenset[str]) -> detector_module.Remotes:
        nonlocal detect_calls
        detect_calls += 1
        return real_detect(start, allowed_hosts)

    monkeypatch.setattr(dashboard_module, "detect_remotes", counting_detect, raising=False)
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    service = GitHubDashboard(lambda: empty_dir, SharpitSettings())

    report = service.dashboard("upstream")
    assert detect_calls == 1
    assert report["status"] == "UNAVAILABLE"
    assert report["unavailableReason"] == (
        "No valid, allowed GitHub upstream remote was detected; upstream context is unknown."
    )
    assert "repositoryContext" in report
    assert report["repositoryContext"]["selectedRemote"] == "upstream"
    assert report["repositoryContext"]["upstreamUnavailableReason"] == "No local git repository was detected"

    # Origin missing or non-GitHub with upstream present: origin unavailable reason uses the single snapshot.
    upstream_only = _project(
        tmp_path / "upstream_only",
        "https://gitlab.com/team/service.git",
        upstream="https://github.com/team/service.git",
    )
    detect_calls = 0
    service2 = GitHubDashboard(lambda: upstream_only, SharpitSettings())
    origin_report = service2.dashboard("origin")
    assert detect_calls == 1
    assert origin_report["status"] == "UNAVAILABLE"
    assert origin_report["unavailableReason"] == (
        "Origin remote host is not github.com or an allowed GitHub Enterprise host"
    )
    assert origin_report["repositoryContext"]["origin"] is None
    assert service2.dashboard("upstream")["status"] == "READY"
