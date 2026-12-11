from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.collectors.github.dashboard import GitHubDashboard
from sharpit.engine.collectors.github.detector import (
    Remotes,
    Repository,
    _parse_remote,
    credential_host,
    detect_remotes,
    detect_repository,
)
from sharpit.engine.collectors.github.token import resolve_token
from sharpit.settings import SharpitSettings

ALLOWED = frozenset({"api.github.com"})


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        pytest.param("https://github.com:/team/service", "team/service", id="https-empty-port"),
        pytest.param(
            "ssh://git@github.com22:/team/service.git", ("github.com22", "team", "service"), id="ssh-empty-port"
        ),
    ],
)
def test_detector_accepts_empty_uri_port(remote: str, expected: str | tuple[str, str, str], tmp_path: Path) -> None:
    if isinstance(expected, str):
        repository = detect_repository(_repo(tmp_path, remote), ALLOWED)
        assert isinstance(repository, Repository)
        assert repository.full_name == expected
    else:
        assert _parse_remote(remote) == expected


def _repo(root: Path, remote: str, branch: str = "main") -> Path:
    git = root / ".git"
    git.mkdir(parents=True, exist_ok=True)
    (git / "config").write_text(
        f'[remote "origin"]\n url = {remote}\n[branch "{branch}"]\n merge = refs/heads/{branch}\n'
    )
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    return root


def test_detector_https_origin(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.detectsHttpsGithubOrigin
    result = detect_repository(_repo(tmp_path, "https://github.com/acme/app.git"), ALLOWED)
    assert isinstance(result, Repository)
    assert result.full_name == "acme/app"
    assert result.api_base_uri == "https://api.github.com/"


def test_detector_scp_like_origin(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.detectsScpLikeGithubOrigin
    result = detect_repository(_repo(tmp_path, "git@github.com:acme/app.git"), ALLOWED)
    assert isinstance(result, Repository)
    assert result.html_url == "https://github.com/acme/app"


def test_detector_configured_enterprise_host(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.detectsConfiguredEnterpriseHost
    result = detect_repository(_repo(tmp_path, "git@ghe.example.com:team/app.git"), frozenset({"ghe.example.com"}))
    assert isinstance(result, Repository)
    assert result.api_base_uri == "https://ghe.example.com/api/v3/"


def test_detector_rejects_non_github_origin(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.rejectsNonGithubOrigin
    result = detect_repository(_repo(tmp_path, "https://gitlab.com/acme/app.git"), ALLOWED)
    assert result == "Origin remote host is not github.com or an allowed GitHub Enterprise host"


def test_detector_reads_worktree_commondir(tmp_path: Path) -> None:
    common = tmp_path / "common"
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "config").write_text('[remote "origin"]\n url = https://github.com/acme/worktree.git\n')
    (common / "HEAD").write_text("ref: refs/heads/main\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    gitdir = common / "worktrees" / "linked"
    gitdir.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "commondir").write_text("../..\n")
    (gitdir / "HEAD").write_text("ref: refs/heads/feature\n")
    result = detect_repository(worktree, ALLOWED)
    assert isinstance(result, Repository)
    assert result.full_name == "acme/worktree"
    assert result.local_branch == "feature"


def test_detector_walks_up_like_bootui(tmp_path: Path) -> None:
    root = _repo(tmp_path / "project", "https://github.com/acme/app.git")
    child = root / "src" / "pkg"
    child.mkdir(parents=True)
    result = detect_repository(child, ALLOWED)
    assert isinstance(result, Repository)
    assert result.full_name == "acme/app"


def test_dashboard_only_reads_local_repository_state(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.dashboardOnlyReadsLocalRepositoryState
    root = _repo(tmp_path, "https://github.com/acme/app.git")

    class NoNetwork:
        def refresh(self, _repo: Repository) -> dict[str, object]:
            raise AssertionError("dashboard called GitHub client")

    report = GitHubDashboard(lambda: root, SharpitSettings(), NoNetwork()).dashboard()
    assert report["status"] == "READY"
    assert report["connected"] is False
    assert report["repository"]["fullName"] == "acme/app"
    assert report["credential"]["source"] == "not connected"
    assert report["copilotUsage"]["unavailableReason"] == "Connect to GitHub to probe Copilot usage reports"


def test_dashboard_reports_unavailable_outside_github_repository(tmp_path: Path) -> None:
    # ported: GitHubDashboardServiceTests.reportsUnavailableOutsideGitHubRepository
    report = GitHubDashboard(lambda: tmp_path, SharpitSettings()).dashboard()
    assert report["available"] is False
    assert report["status"] == "UNAVAILABLE"
    assert report["unavailableReason"] == "No local git repository was detected"


def test_detect_remotes_reports_required_origin_reasons(tmp_path: Path) -> None:
    no_repository = detect_remotes(tmp_path, ALLOWED)
    assert no_repository == Remotes(
        None,
        None,
        "No local git repository was detected",
        "No local git repository was detected",
    )

    repository = tmp_path / "repository"
    git = repository / ".git"
    git.mkdir(parents=True)
    (git / "config").write_text('[remote "upstream"]\n url = https://github.com/team/service.git\n')
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    without_origin = detect_remotes(repository, ALLOWED)
    assert without_origin == Remotes(
        None,
        Repository(
            "team",
            "service",
            "team/service",
            "github.com",
            "https://api.github.com/",
            "https://github.com/team/service",
            "main",
            None,
        ),
        None,
        "No GitHub origin remote was detected",
    )
    assert Remotes(None, None, "same upstream reason", "origin unavailable") != Remotes(
        None, None, "same upstream reason", "origin rejected"
    )


def test_github_golden_shape_23(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from examples.fastapi_sample.app import create_app
    from fastapi.testclient import TestClient

    monkeypatch.chdir(tmp_path)
    response = TestClient(create_app(show_banner=False), base_url="http://localhost", client=("127.0.0.1", 50000)).get(
        "/sharpit/api/github"
    )
    golden = Path(__file__).parents[3] / "fixtures/bootui/2.3.0/github/captured.json"
    assert response.status_code == 200
    expected = json.loads(golden.read_text())
    # BootUI 2.6.0 (GitHubDashboardService.java:198-204, GitHubRepositoryDetector.java:28-30) adds
    # repositoryContext as the last key on every report, including UNAVAILABLE outside a git repository.
    expected_with_context = expected | {
        "repositoryContext": {
            "selectedRemote": "origin",
            "origin": None,
            "upstream": None,
            "upstreamUnavailableReason": "No local git repository was detected",
        }
    }
    body = response.json()
    assert set(body) == set(expected_with_context)
    assert list(body)[-1] == "repositoryContext"
    assert body == expected_with_context


def test_github_refresh_is_not_a_tool() -> None:
    from sharpit.engine.panels04 import tool_definitions

    tools, commands = tool_definitions()
    assert "get_github_dashboard" in {tool.name for tool in tools}
    assert "github" in commands.values()
    assert "github_refresh" not in {tool.name for tool in tools}
    assert "github_refresh" not in commands


def test_detector_api_host_origin_gets_enterprise_api_base(tmp_path: Path) -> None:
    # BootUI apiBaseUri (GitHubRepositoryDetector.java:242-248): only github.com and ssh.github.com use api.github.com/
    result = detect_repository(_repo(tmp_path, "https://api.github.com/o/r"), ALLOWED)
    assert isinstance(result, Repository)
    assert result.api_base_uri == "https://api.github.com/api/v3/"


def test_detector_ssh_github_host_links_to_github_com(tmp_path: Path) -> None:
    # BootUI htmlHost (GitHubRepositoryDetector.java:250-253)
    result = detect_repository(_repo(tmp_path, "ssh://git@ssh.github.com:443/o/r.git"), ALLOWED)
    assert isinstance(result, Repository)
    assert result.html_url == "https://github.com/o/r"


def test_detector_reports_missing_origin(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text('[remote "upstream"]\n url = https://github.com/o/r.git\n')
    assert detect_repository(tmp_path, ALLOWED) == "No GitHub origin remote was detected"


def test_detector_skips_oversized_config(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/o/r.git")
    with (root / ".git" / "config").open("a") as config:
        config.write("# " + "x" * (2 * 1024 * 1024) + "\n")
    assert detect_repository(root, ALLOWED) == "No GitHub origin remote was detected"


def test_detector_skips_oversized_head(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/o/r.git")
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main" + " " * (2 * 1024 * 1024) + "\n")
    result = detect_repository(root, ALLOWED)
    assert isinstance(result, Repository)
    assert result.local_branch is None


def _detect_or_error(start: Path) -> object:
    """The detector's answer, or the exception it let escape (a 500 on the GET route)."""
    try:
        return detect_repository(start, ALLOWED)
    except (OSError, RuntimeError) as exc:
        return repr(exc)


def test_detector_degrades_when_start_cannot_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self!r}")

    root = _repo(tmp_path, "https://github.com/o/r.git")
    monkeypatch.setattr(Path, "resolve", loop)
    assert _detect_or_error(root) == "No local git repository was detected"


def test_detector_degrades_when_gitdir_pointer_cannot_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {tmp_path / 'loop'}\n")
    original = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "loop":
            raise OSError("Too many levels of symbolic links")
        return original(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert _detect_or_error(worktree) == "No local git repository was detected"


def test_github_module_tools_are_exactly_the_dashboard() -> None:
    from sharpit.engine.tools04 import github

    assert {tool.name for tool in github.TOOLS} == {"get_github_dashboard"}


@pytest.mark.parametrize(
    ("remote", "host", "api_base"),
    [
        ("https://GITHUB.COM:443/team/service.git", "github.com", "https://api.github.com/"),
        ("ssh://git@SSH.GITHUB.COM:443/team/service.git", "ssh.github.com", "https://api.github.com/"),
        ("ssh://git@GHE-ONE.EXAMPLE:2222/team/service.git", "ghe-one.example", "https://ghe-one.example/api/v3/"),
        ("https://GHE-TWO.EXAMPLE:8443/team/service.git", "ghe-two.example", "https://ghe-two.example/api/v3/"),
    ],
)
def test_credential_lookup_uses_the_detected_host_without_the_git_transport_port(
    tmp_path: Path, remote: str, host: str, api_base: str
) -> None:
    # ported: GitHubRepositoryDetectorTests.credentialLookupUsesTheDetectedHostWithoutTheGitTransportPort
    repository = detect_repository(_repo(tmp_path / "app", remote), frozenset({"ghe-one.example", "ghe-two.example"}))
    assert isinstance(repository, Repository)
    assert repository.host == host
    assert repository.api_base_uri == api_base
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / ("gh.exe" if sys.platform == "win32" else "gh")).write_bytes(b"")
    (bin_dir / ("gh.exe" if sys.platform == "win32" else "gh")).chmod(0o755)
    commands: list[list[str]] = []

    def no_credentials(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args[1:])
        raise OSError("No credentials in fixture")

    assert resolve_token(repository.host, 1.0, {"PATH": str(bin_dir)}, no_credentials) is None
    credential_host = "github.com" if host == "ssh.github.com" else host
    assert commands == [["auth", "token", "--hostname", credential_host]]


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/team/service/",
        "https://github.com/team/service.git/",
        "git@github.com:team/service/",
        "git@github.com:team/service.git/",
    ],
)
def test_detector_trailing_slash_remotes_valid_for_origin_and_upstream(tmp_path: Path, remote: str) -> None:
    # ported: GitHubRepositoryDetectorTests.trailingSlashRemotesRemainValidForBothOriginAndUpstream
    root = _repo(tmp_path, remote)
    with (root / ".git" / "config").open("a", encoding="utf-8", newline="\n") as config:
        config.write(f'[remote "upstream"]\n    url = {remote}\n')
    remotes = detect_remotes(root, ALLOWED)
    assert remotes.origin is not None
    assert remotes.origin.full_name == "team/service"
    assert remotes.origin.html_url == "https://github.com/team/service"
    assert remotes.upstream == remotes.origin
    assert remotes.upstream_unavailable_reason is None
    assert detect_repository(root, ALLOWED) == remotes.origin


def test_detector_discovers_only_configured_upstream_without_exposing_userinfo(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.discoversOnlyTheConfiguredUpstreamWithoutChangingOriginOrExposingUserInfo
    root = _repo(tmp_path, "https://origin-token@github.com/fork/service.git")
    with (root / ".git" / "config").open("a", encoding="utf-8", newline="\n") as config:
        config.write(
            '[remote "upstream"]\n'
            "    url = https://user:upstream-token@ghe.example.com/team/service.git\n"
            '[remote "another"]\n'
            "    url = https://ignored.example.com/team/service.git\n"
        )
    allowed = frozenset({"ghe.example.com"})
    remotes = detect_remotes(root, allowed)
    assert remotes.origin is not None
    assert remotes.origin.full_name == "fork/service"
    assert remotes.upstream is not None
    assert remotes.upstream.host == "ghe.example.com"
    assert remotes.upstream.html_url == "https://ghe.example.com/team/service"
    assert remotes.upstream_unavailable_reason is None
    rendered = repr(remotes)
    assert "token" not in rendered
    assert "user:" not in rendered
    assert "ignored.example.com" not in rendered
    assert detect_repository(root, allowed) == remotes.origin


@pytest.mark.parametrize(
    "remote",
    [
        "file:///tmp/owner/repository",
        "/tmp/owner/repository",
        "https://gitlab.com/team/service.git",
        "https://github.com/team/service/extra",
        "https://github.com/team/service/extra/",
        "https://github.com/team//service/",
        "https://github.com/team/./",
        "https://github.com/team/../service",
        "https://github.com/team/../service/",
        "https://github.com/team/service?token=hidden",
        "https://github.com/team/service/?token=hidden",
        "https://github.com/team/service#hidden",
        "https://github.com/team/service/#hidden",
        "https://github.com/team/secret@repository",
        "not a remote",
        "",
    ],
)
def test_detector_invalid_upstream_remains_unknown_without_losing_origin(tmp_path: Path, remote: str) -> None:
    # ported: GitHubRepositoryDetectorTests.invalidUpstreamRemainsUnknownWithoutLosingOrigin
    root = _repo(tmp_path, "git@github.com:fork/service.git")
    with (root / ".git" / "config").open("a", encoding="utf-8", newline="\n") as config:
        config.write(f'[remote "upstream"]\n    url = {remote}\n')
    remotes = detect_remotes(root, ALLOWED)
    assert remotes.origin is not None
    assert remotes.origin.full_name == "fork/service"
    assert remotes.upstream is None
    assert remotes.upstream_unavailable_reason is not None
    assert "unknown" in remotes.upstream_unavailable_reason
    assert "hidden" not in remotes.upstream_unavailable_reason
    assert "token" not in remotes.upstream_unavailable_reason


def test_detector_missing_upstream_and_oversized_metadata_remain_unknown(tmp_path: Path) -> None:
    # ported: GitHubRepositoryDetectorTests.missingUpstreamAndOversizedMetadataRemainUnknown
    root = _repo(tmp_path, "git@github.com:fork/service.git")
    remotes = detect_remotes(root, frozenset())
    assert remotes.origin is not None
    assert remotes.upstream is None
    assert remotes.upstream_unavailable_reason is not None
    assert "unknown" in remotes.upstream_unavailable_reason

    (root / ".git" / "config").write_text("x" * (256 * 1024 + 1), encoding="utf-8")
    oversized = detect_remotes(root, frozenset())
    assert oversized.origin is None
    assert oversized.upstream is None
    assert oversized.upstream_unavailable_reason is not None
    assert "unknown" in oversized.upstream_unavailable_reason


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/team/service/extra",
        "https://github.com/team/service/extra/",
        "https://github.com/team/./",
        "https://github.com/team/../service",
        "https://github.com/team/../service/",
        "https://github.com/team/service?token=hidden",
        "https://github.com/team/service/?token=hidden",
        "https://github.com/team/service#hidden",
        "https://github.com/team/service/#hidden",
        "https://github.com/team/secret@repository",
        "https://git\thub.com/team/service",
        "https://github.com:abc/team/service",
        "https://x%zz@github.com/team/service",
        "https://github.com/te%zzam/service",
        "https://github.com/team/service\u00a0",
        "\u00a0https://github.com/team/service",
        "https://evil.com\\@github.com/team/service",
        "https://a@b@github.com/team/service",
        "https://github.com/team/serv{ice",
        "https://github.com/team/serv|ice",
        "https://git\u00a0hub.com/team/service",
        "https://github.com\x01/team/service",
        "https://github.com/team/" + ("a" * 101),
        "https://github.com/" + ("a" * 101) + "/service",
    ],
)
def test_detector_rejects_malformed_origin_remotes(tmp_path: Path, remote: str) -> None:
    assert detect_repository(_repo(tmp_path, remote), ALLOWED) == "No GitHub origin remote was detected"


@pytest.mark.parametrize(
    "remote",
    [
        "https://git_hub.com/team/service",
        "https://github..com/team/service",
        "https://-github.com/team/service",
        "https://github-.com/team/service",
        "https://a.123/team/service",
        "https://999.2.3.4/team/service",
        "ssh://git@.ithub.com:22/team/service",
    ],
)
def test_detector_rejects_host_outside_uri_hostname_grammar(tmp_path: Path, remote: str) -> None:
    result = detect_repository(_repo(tmp_path, remote), ALLOWED)
    assert result == "No GitHub origin remote was detected"


def test_detector_accepts_uri_port_above_tcp_range(tmp_path: Path) -> None:
    result = detect_repository(_repo(tmp_path, "https://github.com:99999/team/service"), ALLOWED)
    assert isinstance(result, Repository)
    assert result.full_name == "team/service"


@pytest.mark.parametrize("pointer", ["", "//server/share/x.git", r"\\?\C:\x"])
def test_unsafe_gitdir_pointer_does_not_fall_through_to_enclosing_repository(tmp_path: Path, pointer: str) -> None:
    outer = _repo(tmp_path / "outer", "https://github.com/outer/repo")
    inner = outer / "inner"
    inner.mkdir()
    (inner / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")
    result = detect_repository(inner, ALLOWED)
    assert not isinstance(result, Repository)
    if pointer:
        assert result == "No local git repository was detected"
    else:
        assert result == "No GitHub origin remote was detected"


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/team/service?",
        "https://github.com/team/service/?",
        "https://github.com/team/service#",
        "https://github.com/team/service/#",
        "ssh://git@github.com/team/service?",
        "ssh://git@github.com/team/service#",
        "git@github.com:team/service?",
        "git@github.com:team/service#",
    ],
)
def test_detector_rejects_empty_query_and_fragment(tmp_path: Path, remote: str) -> None:
    assert detect_repository(_repo(tmp_path, remote), ALLOWED) == "No GitHub origin remote was detected"


def test_detector_walk_stops_at_64_levels(tmp_path: Path) -> None:
    root = _repo(tmp_path / "r", "https://github.com/team/service.git")
    depth_63 = root
    for _ in range(63):
        depth_63 = depth_63 / "a"
    depth_64 = depth_63 / "a"
    depth_64.mkdir(parents=True)
    at_63 = detect_repository(depth_63, ALLOWED)
    assert isinstance(at_63, Repository)
    assert at_63.full_name == "team/service"
    assert detect_repository(depth_64, ALLOWED) == "No local git repository was detected"
    assert detect_remotes(depth_64, ALLOWED) == Remotes(
        None,
        None,
        "No local git repository was detected",
        "No local git repository was detected",
    )


@pytest.mark.parametrize(
    "pointer",
    [
        "//server/share/repo.git",
        r"\\server\share\repo.git",
        r"\\?\C:\repo.git",
        r"\\.\pipe\repo",
        r"\?\C:\repo.git",
        r"\.\pipe\repo",
        "/\\server/share/repo.git",
    ],
)
def test_gitdir_unc_pointer_is_not_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pointer: str) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")
    touched: list[str] = []
    orig_resolve = Path.resolve
    orig_is_file = Path.is_file

    def _is_unc_or_device(path: Path) -> bool:
        text = str(path)
        return text.startswith(("//", "\\\\", "/\\"))

    def guarded_resolve(self: Path, strict: bool = False) -> Path:
        if _is_unc_or_device(self):
            touched.append(f"resolve:{self}")
            return self
        return orig_resolve(self, strict)

    def guarded_is_file(self: Path) -> bool:
        if _is_unc_or_device(self):
            touched.append(f"is_file:{self}")
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)
    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    assert detect_repository(worktree, ALLOWED) == "No local git repository was detected"
    assert touched == []


def test_commondir_unc_pointer_is_not_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    gitdir = tmp_path / "gitdir"
    gitdir.mkdir()
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (gitdir / "commondir").write_text("//server/share/common\n", encoding="utf-8")
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    touched: list[str] = []
    orig_resolve = Path.resolve
    orig_is_file = Path.is_file

    def guarded_resolve(self: Path, strict: bool = False) -> Path:
        if "server" in str(self) or "share" in str(self):
            touched.append(f"resolve:{self}")
            return self
        return orig_resolve(self, strict)

    def guarded_is_file(self: Path) -> bool:
        if "server" in str(self) or "share" in str(self):
            touched.append(f"is_file:{self}")
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)
    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    assert detect_repository(worktree, ALLOWED) == "No GitHub origin remote was detected"
    assert touched == []


def test_detector_rejects_oversized_config_above_256_kib(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/o/r.git")
    config = root / ".git" / "config"
    existing = config.read_bytes()
    padding = b"#" + b"x" * (256 * 1024 + 1 - len(existing))
    config.write_bytes(existing + padding)
    assert detect_repository(root, ALLOWED) == "No GitHub origin remote was detected"


def test_detector_rejects_oversized_head_above_8_kib(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/o/r.git")
    head = root / ".git" / "HEAD"
    prefix = b"ref: refs/heads/main"
    head.write_bytes(prefix + b" " * (8192 + 1 - len(prefix)))
    result = detect_repository(root, ALLOWED)
    assert isinstance(result, Repository)
    assert result.local_branch is None


def test_detector_rejects_oversized_gitdir_pointer_above_8_kib(tmp_path: Path) -> None:
    gitdir = tmp_path / "gitdir"
    gitdir.mkdir()
    (gitdir / "config").write_text('[remote "origin"]\n url = https://github.com/o/r.git\n', encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    line = f"gitdir: {gitdir}"
    (worktree / ".git").write_bytes(line.encode("utf-8") + b" " * (8192 + 1 - len(line.encode("utf-8"))))
    assert detect_repository(worktree, ALLOWED) == "No local git repository was detected"


def test_detector_rejects_oversized_commondir_pointer_above_8_kib(tmp_path: Path) -> None:
    common = tmp_path / "common"
    common.mkdir()
    (common / "config").write_text('[remote "origin"]\n url = https://github.com/o/r.git\n', encoding="utf-8")
    gitdir = common / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (gitdir / "commondir").write_bytes(b"../.." + b" " * (8192 + 1 - 5))
    assert detect_repository(worktree, ALLOWED) == "No GitHub origin remote was detected"


def test_detector_config_ignores_ascii_record_separators_as_line_breaks(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/team/service\x1c# ignored")
    assert detect_repository(root, ALLOWED) == "No GitHub origin remote was detected"


def test_detector_nbsp_not_trimmed_in_credential_host() -> None:
    assert credential_host("\u00a0github.com\u00a0") == "\u00a0github.com\u00a0"
    assert credential_host(" \tSSH.GITHUB.COM\n") == "github.com"


def test_credential_host_trims_like_java() -> None:
    assert credential_host("\x01github.com\x1f") == "github.com"
    assert credential_host("\x00SSH.GitHub.com ") == "github.com"
    assert credential_host("\xa0github.com") == "\xa0github.com"


def test_detector_accepts_metadata_at_exact_limits(tmp_path: Path) -> None:
    common = tmp_path / "common"
    common.mkdir()
    config_text = '[remote "origin"]\n url = https://github.com/o/r.git\n'
    config_bytes = config_text.encode("utf-8")
    (common / "config").write_bytes(config_bytes + b"#" + b"x" * (256 * 1024 - len(config_bytes) - 1))
    gitdir = common / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_bytes(b"../.." + b" " * (8192 - 5))
    head_prefix = b"ref: refs/heads/main"
    (gitdir / "HEAD").write_bytes(head_prefix + b" " * (8192 - len(head_prefix)))
    worktree = tmp_path / "wt"
    worktree.mkdir()
    pointer = f"gitdir: {gitdir}".encode()
    (worktree / ".git").write_bytes(pointer + b" " * (8192 - len(pointer)))
    result = detect_repository(worktree, ALLOWED)
    assert isinstance(result, Repository)
    assert result.full_name == "o/r"
    assert result.local_branch == "main"


def test_detector_decodes_percent_encoded_segments_before_validation(tmp_path: Path) -> None:
    decoded = detect_repository(_repo(tmp_path / "decoded", "https://github.com/te%61m/service"), ALLOWED)
    assert isinstance(decoded, Repository)
    assert decoded.full_name == "team/service"

    extra_segment = detect_repository(_repo(tmp_path / "extra", "https://github.com/team%2Fx/service"), ALLOWED)
    assert extra_segment == "No GitHub origin remote was detected"

    malformed = detect_repository(_repo(tmp_path / "malformed", "https://github.com/te%zzam/service"), ALLOWED)
    assert malformed == "No GitHub origin remote was detected"


def test_detector_decodes_non_utf8_config_comments_with_replacement(tmp_path: Path) -> None:
    root = _repo(tmp_path, "https://github.com/team/service")
    (root / ".git" / "config").write_bytes(b'# \xff\n[remote "origin"]\n url = https://github.com/team/service\n')
    result = detect_repository(root, ALLOWED)
    assert isinstance(result, Repository)
