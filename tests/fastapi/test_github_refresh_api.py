"""``POST {api}/github/refresh`` end to end (W7 Task G2): the real client, token resolver and masker are wired; only
the transport is a recording fake (``client.no_redirect_opener`` is patched to put it under urllib)."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.engine.collectors.github.fakes import FakeTransport, ok
from tests.engine.collectors.github.test_github_client import CANARY, FakeProc, _gh_dir, full_routes

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.github import client as client_module
from sharpit.engine.collectors.github import dashboard as dashboard_module
from sharpit.engine.tools import CallContext, call_tool
from sharpit.engine.tools04 import github as tools_github

LOCAL = ("127.0.0.1", 50000)
REFRESH = "/sharpit/api/github/refresh"
REAL_OPENER = client_module.no_redirect_opener


def _repo(root: Path) -> None:
    git = root / ".git"
    git.mkdir()
    (git / "config").write_text('[remote "origin"]\n url = https://github.com/jdubois/boot-ui.git\n')
    (git / "HEAD").write_text("ref: refs/heads/main\n")


def _app(
    monkeypatch: pytest.MonkeyPatch, cwd: Path, routes: dict[str, Any], **options: Any
) -> tuple[TestClient, FakeTransport, Any]:
    monkeypatch.chdir(cwd)
    transport = FakeTransport(routes)
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: REAL_OPENER(transport))
    app = FastAPI()
    handle = install(app, **{"enabled": "ON", "show_banner": False, "config_scan": False, **options})
    return TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False), transport, handle


def _no_process(*_a: Any, **_kw: Any) -> Any:
    raise AssertionError("spawned a process")


@pytest.fixture
def env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "local-token")


def test_refresh_reports_disabled_when_api_refresh_is_disabled(tmp_path: Path, monkeypatch, env_token) -> None:
    # ported: GitHubControllerTests.refreshReportsDisabledWhenApiRefreshIsDisabled
    _repo(tmp_path)
    client, transport, _ = _app(monkeypatch, tmp_path, full_routes(), github_api_enabled=False)
    response = client.post(REFRESH)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "DISABLED"
    assert "SHARPIT_GITHUB_API_ENABLED" in body["message"]
    assert isinstance(body["refreshedAt"], int)
    assert transport.requests == []


def test_refresh_delegates_to_client_when_api_enabled(tmp_path: Path, monkeypatch, env_token) -> None:
    # ported: GitHubControllerTests.refreshDelegatesToClientWhenApiEnabled
    _repo(tmp_path)
    client, transport, _ = _app(monkeypatch, tmp_path, full_routes())
    response = client.post(REFRESH)
    assert response.status_code == 200
    assert response.json()["status"] == "CONNECTED"
    assert response.json()["credential"]["source"] == "GITHUB_TOKEN"
    assert transport.paths()[0] == "/rate_limit"
    assert client.get("/sharpit/api/github").json()["status"] == "CONNECTED"


def test_refresh_reports_unavailable_outside_github_repository(tmp_path: Path, monkeypatch, env_token) -> None:
    # ported: GitHubControllerTests.refreshReportsUnavailableOutsideGitHubRepository
    client, transport, _ = _app(monkeypatch, tmp_path, full_routes())
    response = client.post(REFRESH)
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert response.json()["status"] == "UNAVAILABLE"
    assert transport.requests == []


def test_refresh_surfaces_client_error_report(tmp_path: Path, monkeypatch, env_token) -> None:
    # ported: GitHubControllerTests.refreshSurfacesClientErrorReport
    _repo(tmp_path)
    client, _, _ = _app(monkeypatch, tmp_path, {"/rate_limit": (401, "{}", {})})
    response = client.post(REFRESH)
    assert response.status_code == 200
    assert response.json()["status"] == "ERROR"
    assert response.json()["connected"] is False
    assert response.json()["message"] == "GitHub returned HTTP 401 for rate limits."
    assert client.get("/sharpit/api/github").json()["status"] == "READY"


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"read_only": True}, "sharpit is read-only via SHARPIT_READ_ONLY=true"),
        ({"panels": {"github": {"read_only": True}}}, "Panel is read-only via SHARPIT_PANELS_GITHUB_READ_ONLY=true"),
    ],
    ids=["global", "panel"],
)
def test_github_refresh_refused_read_only_client_not_called(
    tmp_path: Path, monkeypatch, options: dict[str, Any], reason: str
) -> None:
    _repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "local-token")
    client, transport, handle = _app(monkeypatch, tmp_path, full_routes(), **options)
    monkeypatch.setattr(subprocess, "Popen", _no_process)
    response = client.post(REFRESH)
    assert response.status_code == 403
    assert response.json()["reason"] == reason
    assert transport.requests == []
    assert handle.context.peek("github-dashboard") is None


def _gh_popen(*_a: Any, **_kw: Any) -> FakeProc:
    return FakeProc(f"{CANARY}\n".encode(), 0, hangs=False)


def _timeout(_request: Any) -> Any:
    raise TimeoutError("timed out")


@pytest.mark.parametrize("source", ["GITHUB_TOKEN", "GH_TOKEN", "gh auth token"])
@pytest.mark.parametrize(
    "rate", [(401, '{"message":"Bad credentials"}', {}), _timeout, ok("{not json")], ids=["401", "timeout", "malformed"]
)
def test_github_token_never_in_output(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture, source: str, rate: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    _repo(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    if source == "gh auth token":
        monkeypatch.setenv("PATH", str(_gh_dir(tmp_path.parent / f"{tmp_path.name}-bin")))
        monkeypatch.setattr(subprocess, "Popen", _gh_popen)
    else:
        monkeypatch.setenv(source, CANARY)
    client, transport, handle = _app(monkeypatch, tmp_path, full_routes() | {"/rate_limit": rate}, mcp_enabled="ON")
    refreshed = client.post(REFRESH)
    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "ERROR"
    assert transport.requests[0].get_header("Authorization") == f"Bearer {CANARY}"
    outputs = [
        refreshed.text,
        client.get("/sharpit/api/github").text,
        json.dumps(call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="mcp")),
        json.dumps(call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="cli")),
        caplog.text,
    ]
    assert [CANARY in output for output in outputs] == [False] * len(outputs)


def test_github_token_never_in_output_after_a_cached_refresh(tmp_path: Path, monkeypatch) -> None:
    _repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY)
    client, _, handle = _app(monkeypatch, tmp_path, full_routes(), mcp_enabled="ON")
    refreshed = client.post(REFRESH)
    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "CONNECTED"
    cached = json.dumps(call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="mcp"))
    assert '"status": "CONNECTED"' in cached
    assert CANARY not in cached
    assert CANARY not in client.get("/sharpit/api/github").text


@pytest.mark.parametrize(
    "route",
    [
        ("/repos/jdubois/boot-ui/actions/artifacts", '{"total_count": 1e999}'),
        ("/rate_limit", '{"resources":{"core":{"limit":NaN,"remaining":NaN}}}'),
    ],
    ids=["inf", "nan"],
)
def test_github_refresh_odd_numbers_never_answer_500(tmp_path: Path, monkeypatch, route: tuple[str, str]) -> None:
    _repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY)
    path, body = route
    client, _, _ = _app(monkeypatch, tmp_path, full_routes() | {path: ok(body)})
    response = client.post(REFRESH)
    assert response.status_code == 200
    assert response.json()["status"] in {"CONNECTED", "ERROR"}
    assert CANARY not in response.text


@pytest.mark.parametrize(
    "query",
    [
        "?remote=",
        "?remote",
        "?remote=%20",
        "?remote=Origin",
        "?Remote=origin",
        "?remote=origin&REMOTE=upstream",
        "?remote=origin&remote=upstream",
        "?remote=upstream&remote=upstream",
        "?remote=other",
        "?remote=https://github.com/other/repo",
        "?remote=file:///tmp/o/r",
        "?%72emote=bad",
        "?remote=origin+",
        "?remote=origin;remote=upstream",
    ],
)
def test_raw_query_rejection_precedes_io_and_cache_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path, env_token: None, query: str
) -> None:
    # ported: GitHubControllerTests.rawQueryRejectionPrecedesIoAndCacheChangesOnBothSpringTransports
    # ported: BootUiQuarkusGitHubResourceTest.rawQueryRejectsEmptyBareAndDuplicateRemoteBeforeChangingCachedData
    # ported: GitHubResourceTest.arbitraryAndEmptyTargetsAreRejected
    _repo(tmp_path)
    token_calls = 0

    def spy_token(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal token_calls
        token_calls += 1
        return None

    monkeypatch.setattr(tools_github, "resolve_token", spy_token)
    client, transport, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir))
    cached = client.post(REFRESH).json()
    before_requests = len(transport.requests)
    token_calls = 0

    detect_calls = 0
    real_detect = dashboard_module.detect_remotes if hasattr(dashboard_module, "detect_remotes") else None

    def spy_detect(*args: Any, **kwargs: Any) -> Any:
        nonlocal detect_calls
        detect_calls += 1
        assert real_detect is not None
        return real_detect(*args, **kwargs)

    monkeypatch.setattr(dashboard_module, "detect_remotes", spy_detect, raising=False)

    get_resp = client.get(f"/sharpit/api/github{query}")
    post_resp = client.post(f"{REFRESH}{query}")

    for resp in (get_resp, post_resp):
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.json() == {"error": "GitHub remote must be origin or upstream"}

    assert token_calls == 0
    assert detect_calls == 0
    assert len(transport.requests) == before_requests
    assert client.get("/sharpit/api/github").json() == cached


def test_percent_encoded_remote_key_is_accepted_on_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text(
        '[remote "origin"]\n url = https://github.com/fork/service.git\n'
        '[remote "upstream"]\n url = https://ghe.example.com/team/service.git\n',
        encoding="utf-8",
    )
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    client, _, _ = _app(
        monkeypatch,
        tmp_path,
        full_routes(),
        state_dir=str(tmp_state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )
    response = client.get("/sharpit/api/github?%72emote=upstream")
    assert response.status_code == 200
    body = response.json()
    assert body["repository"]["host"] == "ghe.example.com"
    assert "repositoryContext" in body
    assert body["repositoryContext"]["selectedRemote"] == "upstream"


@pytest.mark.parametrize(
    ("query", "expected_message"),
    [
        ("?Remote=origin&foo=1", "GitHub remote must be origin or upstream"),
        ("?remote=bad&foo=1", "GitHub remote must be origin or upstream"),
        ("?remote=ghp_CANARY_VALUE&foo=1", "GitHub remote must be origin or upstream"),
        ("?foo=ghp_CANARY_VALUE", "GitHub refresh query is invalid"),
        ("?ExpectedHost=github.com&expectedRepository=team/service", "GitHub refresh query is invalid"),
        (
            "?expectedHost=github.com&expectedRepository=team/service&extra=ghp_CANARY_VALUE",
            "GitHub refresh query is invalid",
        ),
        ("?expectedHost=github.com", "GitHub refresh target identity is invalid"),
        ("?expectedRepository=team/service", "GitHub refresh target identity is invalid"),
        ("?expectedHost=&expectedRepository=team/service", "GitHub refresh target identity is invalid"),
        (
            "?expectedHost=github.com&expectedHost=github.com&expectedRepository=team/service",
            "GitHub refresh target identity is invalid",
        ),
        ("?expectedHost=github.com&expectedRepository=service", "GitHub refresh target identity is invalid"),
        ("?expectedHost=github.com&expectedRepository=a/b/c", "GitHub refresh target identity is invalid"),
        (f"?expectedHost={'a' * 254}&expectedRepository=team/service", "GitHub refresh target identity is invalid"),
        ("?expectedHost=github.com%0A&expectedRepository=team/service", "GitHub refresh target identity is invalid"),
        ("?expectedHost=github.com&expectedRepository=team/service%0A", "GitHub refresh target identity is invalid"),
        ("?expectedHost=ghp_CANARY_VALUE&expectedRepository=team/service", "GitHub refresh target identity is invalid"),
    ],
)
def test_refresh_400_precedence_and_canary_never_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path, query: str, expected_message: str
) -> None:
    _repo(tmp_path)
    detect_calls = 0
    token_calls = 0

    def spy_detect(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal detect_calls
        detect_calls += 1
        raise AssertionError("detection called on 400")

    def spy_token(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal token_calls
        token_calls += 1
        raise AssertionError("token called on 400")

    monkeypatch.setattr(dashboard_module, "detect_remotes", spy_detect, raising=False)
    monkeypatch.setattr(tools_github, "resolve_token", spy_token)
    client, transport, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir))

    response = client.post(f"{REFRESH}{query}")
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"error": expected_message}
    assert "ghp_CANARY_VALUE" not in response.text
    assert detect_calls == 0
    assert token_calls == 0
    assert transport.requests == []


def test_github_unexpected_value_error_is_not_echoed_as_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    _repo(tmp_path)
    monkeypatch.setattr(
        dashboard_module,
        "detect_remotes",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("CANARY_INTERNAL_VALUE")),
        raising=False,
    )
    client, _, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir))

    response = client.get("/sharpit/api/github")
    assert response.status_code == 500
    assert "CANARY_INTERNAL_VALUE" not in response.text


def test_github_refresh_reads_only_the_query_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path, env_token: None
) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text(
        '[remote "origin"]\n url = https://github.com/fork/service.git\n'
        '[remote "upstream"]\n url = https://ghe.example.com/team/service.git\n',
        encoding="utf-8",
    )
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    client, _, _ = _app(
        monkeypatch,
        tmp_path,
        full_routes(),
        state_dir=str(tmp_state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )

    response = client.post(REFRESH, data={"remote": "upstream"})
    assert response.status_code == 200
    body = response.json()
    assert body["repository"]["fullName"] == "fork/service"
    assert "repositoryContext" in body
    assert body["repositoryContext"]["selectedRemote"] == "origin"


def test_guard_precedes_query_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path) -> None:
    _repo(tmp_path)
    detect_calls = 0

    def spy_detect(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal detect_calls
        detect_calls += 1
        raise AssertionError("detection called despite guard")

    monkeypatch.setattr(dashboard_module, "detect_remotes", spy_detect, raising=False)

    # Read-only panel -> 403 PANEL_ACCESS_DENIED before 400 parse
    ro_panel_client, _, _ = _app(
        monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir), panels={"github": {"read_only": True}}
    )
    ro_panel = ro_panel_client.post(f"{REFRESH}?remote=bogus")
    assert ro_panel.status_code == 403
    assert ro_panel.json()["error"] == "sharpit panel access denied"
    assert ro_panel.json()["reason"] == "Panel is read-only via SHARPIT_PANELS_GITHUB_READ_ONLY=true"

    # Global read-only -> 403 PANEL_ACCESS_DENIED before 400 parse
    ro_global_client, _, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir), read_only=True)
    ro_global = ro_global_client.post(f"{REFRESH}?remote=bogus")
    assert ro_global.status_code == 403
    assert ro_global.json()["error"] == "sharpit panel access denied"
    assert ro_global.json()["reason"] == "sharpit is read-only via SHARPIT_READ_ONLY=true"

    # Disabled panel -> 403 on GET before 400 parse
    disabled_client, _, _ = _app(
        monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir), panels={"github": {"enabled": False}}
    )
    assert disabled_client.get("/sharpit/api/github?remote=bogus").status_code == 403

    # Cross-site header -> 403 before 400 parse
    normal_client, _, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir))
    assert normal_client.post(f"{REFRESH}?remote=bogus", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403

    # Missing token for non-localhost caller -> 401 before 400 parse
    remote_client, _, _ = _app(
        monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir), allow_non_localhost=True
    )
    remote_client_nonlocal = TestClient(
        remote_client.app, base_url="http://localhost", client=("198.51.100.10", 50000), raise_server_exceptions=False
    )
    assert remote_client_nonlocal.post(f"{REFRESH}?remote=bogus").status_code == 401

    # Inactive console -> 404 before 400 parse
    inactive_client, _, _ = _app(monkeypatch, tmp_path, full_routes(), state_dir=str(tmp_state_dir), enabled="OFF")
    assert inactive_client.get("/sharpit/api/github?remote=bogus").status_code == 404
    assert inactive_client.post(f"{REFRESH}?Remote=x").status_code == 404
    assert detect_calls == 0
