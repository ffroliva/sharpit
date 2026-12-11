from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from examples.fastapi_sample.app import create_app
from fastapi.testclient import TestClient
from starlette.requests import Request
from tests.engine.collectors.github.fakes import FakeTransport
from tests.engine.collectors.github.test_github_client import full_routes

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.github import client as client_module
from sharpit.engine.tools import TOOLS, CallContext, RpcError, call_tool
from sharpit.engine.tools04 import github as tools_github
from sharpit.fastapi.routes.github import build_routes


def test_github_controller_dashboard_returns_local_state(tmp_path: Path, monkeypatch, no_side_effects) -> None:
    # ported: GitHubControllerTests.dashboardReturnsLocalRepositoryState
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text('[remote "origin"]\n url = https://github.com/acme/app.git\n')
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("spawned process"))
    )
    app = FastAPI()
    handle = install(app, show_banner=False, state_dir=str(no_side_effects.state_dir))
    route = build_routes(handle.context)[0]
    request = Request(
        {"type": "http", "method": "GET", "path": "/api/github", "headers": [], "query_string": b"", "path_params": {}}
    )
    response = route.endpoint(request)
    assert response.status_code == 200
    assert response.body
    assert b'"status":"READY"' in response.body


def test_github_controller_dashboard_reports_unavailable(tmp_path: Path, monkeypatch, tmp_state_dir: Path) -> None:
    # ported: GitHubControllerTests.dashboardReportsUnavailableOutsideGitHubRepository
    monkeypatch.chdir(tmp_path)
    app = create_app(show_banner=False, state_dir=str(tmp_state_dir))
    response = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)).get("/sharpit/api/github")
    assert response.status_code == 200
    assert response.json()["status"] == "UNAVAILABLE"


def test_github_reads_spawn_no_process_and_mcp_is_read_only(tmp_path: Path, monkeypatch, no_side_effects) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("spawned process"))
    )
    app = FastAPI()
    handle = install(app, show_banner=False, state_dir=str(no_side_effects.state_dir), mcp_enabled="ON")
    request = Request(
        {"type": "http", "method": "GET", "path": "/api/github", "headers": [], "query_string": b"", "path_params": {}}
    )
    route = build_routes(handle.context)[0]
    response = route.endpoint(request)
    assert response.status_code == 200
    assert b'"status":"UNAVAILABLE"' in response.body
    result = call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="mcp")
    assert result["status"] == "UNAVAILABLE"


def _get_and_mcp(tmp_path: Path, monkeypatch, state_dir: Path) -> str:
    monkeypatch.chdir(tmp_path)
    handle = install(FastAPI(), show_banner=False, state_dir=str(state_dir), mcp_enabled="ON")
    request = Request(
        {"type": "http", "method": "GET", "path": "/api/github", "headers": [], "query_string": b"", "path_params": {}}
    )
    body = build_routes(handle.context)[0].endpoint(request).body
    tool = call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="mcp")
    return bytes(body).decode() + json.dumps(tool)


@pytest.mark.parametrize(
    "remote", ["https://user:ghp_x@github.com/o/r.git", "user:ghp_x@github.com:o/r.git"], ids=["https", "scp"]
)
def test_github_origin_credentials_never_reach_output(tmp_path: Path, monkeypatch, no_side_effects, remote) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text(f'[remote "origin"]\n url = {remote}\n')
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    output = _get_and_mcp(tmp_path, monkeypatch, no_side_effects.state_dir)
    assert '"fullName":"o/r"' in output.replace(" ", "")
    assert "ghp_x" not in output
    assert "user:" not in output


def test_github_config_secrets_never_reach_output(tmp_path: Path, monkeypatch, no_side_effects) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "config").write_text(
        '[remote "origin"]\n url = https://github.com/o/r.git\n'
        "[http]\n extraheader = AUTHORIZATION: bearer ghp_y\n"
        "[credential]\n helper = !f() { echo password=ghp_y; }; f\n"
    )
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    output = _get_and_mcp(tmp_path, monkeypatch, no_side_effects.state_dir)
    assert '"fullName":"o/r"' in output.replace(" ", "")
    assert "ghp_y" not in output


def _dual_remote_repo(root: Path, origin_url: str, upstream_url: str) -> None:
    git = root / ".git"
    git.mkdir(parents=True, exist_ok=True)
    (git / "config").write_text(
        f'[remote "origin"]\n url = {origin_url}\n[remote "upstream"]\n url = {upstream_url}\n',
        encoding="utf-8",
    )
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def test_github_context_never_carries_remote_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    # ported: GitHubControllerTests.optionalRemoteSelectionKeepsDefaultOriginAndRejectsArbitraryTargets
    _dual_remote_repo(
        tmp_path,
        "https://origin-canary@github.com/fork/service.git",
        "https://user:ghp_CANARY@ghe.example.com/team/service.git",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "enterprise-token")
    monkeypatch.setenv("GH_HOST", "ghe.example.com")
    transport = FakeTransport(full_routes())
    real_opener = client_module.no_redirect_opener
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: real_opener(transport))

    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        mcp_enabled="ON",
        state_dir=str(tmp_state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    origin_get = client.get("/sharpit/api/github")
    upstream_get = client.get("/sharpit/api/github?remote=upstream")
    upstream_post = client.post("/sharpit/api/github/refresh?remote=upstream")
    mismatch_post = client.post("/sharpit/api/github/refresh?expectedHost=github.com&expectedRepository=wrong/repo")
    mcp_payload = call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="mcp")
    cli_payload = call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via="cli")

    assert upstream_get.status_code == 200
    upstream_body = upstream_get.json()
    assert "repositoryContext" in upstream_body
    assert upstream_body["repository"]["host"] == "ghe.example.com"
    assert upstream_body["repositoryContext"]["upstream"] == {
        "name": "upstream",
        "fullName": "team/service",
        "host": "ghe.example.com",
        "htmlUrl": "https://ghe.example.com/team/service",
    }
    outputs = [
        origin_get.text,
        upstream_get.text,
        upstream_post.text,
        mismatch_post.text,
        json.dumps(mcp_payload),
        json.dumps(cli_payload),
    ]
    for output in outputs:
        assert "CANARY" not in output
        assert "user:" not in output
        assert "@ghe" not in output


def test_github_get_upstream_makes_no_network_or_token_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_side_effects: Any
) -> None:
    # ported: GitHubControllerTests.reactiveTransportBindsExplicitRemoteWithoutCallingTheNetwork
    _dual_remote_repo(
        tmp_path,
        "https://github.com/fork/service.git",
        "https://user:ghp_CANARY@ghe.example.com/team/service.git",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        tools_github,
        "resolve_token",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("token resolver called on GET")),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess spawned on GET")),
    )
    monkeypatch.setattr(
        client_module,
        "no_redirect_opener",
        lambda: (_ for _ in ()).throw(AssertionError("network opener called on GET")),
    )

    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        state_dir=str(no_side_effects.state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )
    route = build_routes(handle.context)[0]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/github",
            "headers": [],
            "query_string": b"remote=upstream",
            "path_params": {},
        }
    )
    response = route.endpoint(request)
    assert response.status_code == 200
    body = json.loads(bytes(response.body).decode())
    assert body["status"] == "READY"
    assert body["repository"]["host"] == "ghe.example.com"
    assert "repositoryContext" in body
    assert body["repositoryContext"]["selectedRemote"] == "upstream"
    assert "CANARY" not in bytes(response.body).decode()


def test_github_mcp_and_cli_stay_on_origin_with_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    _dual_remote_repo(
        tmp_path,
        "https://github.com/fork/service.git",
        "https://ghe.example.com/team/service.git",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "enterprise-token")
    monkeypatch.setenv("GH_HOST", "ghe.example.com")
    transport = FakeTransport(full_routes())
    real_opener = client_module.no_redirect_opener
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: real_opener(transport))

    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        mcp_enabled="ON",
        state_dir=str(tmp_state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    refreshed = client.post("/sharpit/api/github/refresh?remote=upstream")
    assert refreshed.status_code == 200
    assert refreshed.json()["repository"]["fullName"] == "team/service"

    tool_def = next(tool for tool in TOOLS if tool.name == "get_github_dashboard")
    assert tool_def.input_schema == {"type": "object", "properties": {}, "additionalProperties": False}

    # MCP and CLI stay on origin, ignore an arbitrary remote arg, and do not touch network/token.
    monkeypatch.setattr(
        tools_github,
        "resolve_token",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("token resolver called on MCP/CLI")),
    )
    for via in ("mcp", "cli"):
        result = call_tool(CallContext(handle.context, {}), "get_github_dashboard", {}, via=via)
        assert result["repository"]["fullName"] == "fork/service"
        assert "repositoryContext" in result
        assert result["repositoryContext"]["selectedRemote"] == "origin"

        with pytest.raises(RpcError, match="Unexpected tool argument: remote"):
            call_tool(CallContext(handle.context, {}), "get_github_dashboard", {"remote": "upstream"}, via=via)

    handler_result = tool_def.handler(CallContext(handle.context, {}), {"remote": "upstream"})
    assert handler_result["repository"]["fullName"] == "fork/service"
    assert handler_result["repositoryContext"]["selectedRemote"] == "origin"

    cli_http = client.post("/sharpit/api/cli/tools/get_github_dashboard", json={})
    assert cli_http.status_code == 200
    assert cli_http.json()["repository"]["fullName"] == "fork/service"
    assert cli_http.json()["repositoryContext"]["selectedRemote"] == "origin"
    assert client.post("/sharpit/api/cli/tools/get_github_dashboard", json={"remote": "upstream"}).status_code == 400


def test_github_routes_pass_the_selected_remote_to_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    # ported: GitHubControllerTests.optionalRemoteSelectionKeepsDefaultOriginAndRejectsArbitraryTargets
    _dual_remote_repo(
        tmp_path,
        "https://github.com/fork/service.git",
        "https://ghe.example.com/team/service.git",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "enterprise-token")
    monkeypatch.setenv("GH_HOST", "ghe.example.com")
    transport = FakeTransport(full_routes())
    real_opener = client_module.no_redirect_opener
    monkeypatch.setattr(client_module, "no_redirect_opener", lambda: real_opener(transport))

    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        state_dir=str(tmp_state_dir),
        github_allowed_api_hosts=("api.github.com", "ghe.example.com"),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    upstream_refresh = client.post("/sharpit/api/github/refresh?remote=upstream")
    assert upstream_refresh.status_code == 200
    assert upstream_refresh.json()["repository"]["fullName"] == "team/service"

    origin_get = client.get("/sharpit/api/github")
    assert origin_get.status_code == 200
    origin_body = origin_get.json()
    assert origin_body["status"] == "READY"
    assert origin_body["repository"]["fullName"] == "fork/service"
    assert "repositoryContext" in origin_body
    assert origin_body["repositoryContext"]["selectedRemote"] == "origin"


def test_github_get_ignores_unknown_and_refresh_only_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_state_dir: Path
) -> None:
    _dual_remote_repo(
        tmp_path,
        "https://github.com/fork/service.git",
        "https://ghe.example.com/team/service.git",
    )
    monkeypatch.chdir(tmp_path)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_state_dir))
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    response = client.get("/sharpit/api/github?expectedHost=github.com&foo=1")
    assert response.status_code == 200
    body = response.json()
    assert body["repository"]["fullName"] == "fork/service"
    assert "repositoryContext" in body
    assert body["repositoryContext"]["selectedRemote"] == "origin"
