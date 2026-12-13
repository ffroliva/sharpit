"""``security`` advisor routes, MCP tools and CLI scan over a real FastAPI app (WAVE-B contract §1, §2)."""

from __future__ import annotations

import builtins
import importlib.util
import io
import os
import sys
import tokenize
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from conftest import get_paths
from fastapi import FastAPI
from sharpit import install
from sharpit.fastapi.introspector import FastApiIntrospector

API = "/sharpit/api/security"
MCP = "/sharpit/api/mcp"
LOCAL = ("127.0.0.1", 50000)


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)
    app.post("/items")(lambda: "created")
    return app


def client_for(app: Any = None, **options: Any) -> TestClient:
    app = app if app is not None else _app()
    install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON", cli_enabled=True, **options)
    return TestClient(app, base_url="http://localhost", client=LOCAL)


def _scan(client: TestClient) -> dict[str, Any]:
    response = client.post(f"{API}/scan")
    assert response.status_code == 200, response.text  # the scan route exists and answered before its body is read
    return response.json()


def _mcp(client: TestClient, method: str, params: dict[str, Any] | None = None) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(MCP, json=body).json()


def test_scan_through_the_route_finds_wildcard_credentials(tmp_path: Path):
    response = client_for(state_dir=str(tmp_path)).post(f"{API}/scan")
    assert response.status_code == 200
    assert "SEC-CORS-002" in [r["id"] for r in response.json()["results"]]


def test_websocket_route_marks_origin_coverage_incomplete_without_a_finding(tmp_path: Path):
    # ported: WebSocketOriginRuleTests.absenceAndUnknownPoliciesNeverManufactureUsableEvidence.
    app = FastAPI()

    @app.websocket("/ws")
    async def websocket(_socket: Any) -> None:
        pytest.fail("the security scan attempted a WebSocket handshake")

    client = client_for(app, state_dir=str(tmp_path))
    report = _scan(client)

    assert report["scan"]["status"] == "PARTIAL"
    assert report["evidence"]["coverageComplete"] is False
    assert (
        report["evidence"]["limitations"].count(
            "WebSocket origin policy coverage is incomplete: only supported, already-held native declarations are "
            "inspected; unexposed policies, custom interceptors, authentication and actual handshake acceptance are "
            "not assessed."
        )
        == 1
    )
    assert "SEC-WS-001" not in [result["id"] for result in report["results"]]
    assert "origins reviewed" not in report["scan"]["message"]


def test_no_websocket_route_leaves_security_report_unchanged(tmp_path: Path):
    # ported: WebSocketOriginRuleTests.absenceAndUnknownPoliciesNeverManufactureUsableEvidence.
    report = _scan(client_for(FastAPI(), state_dir=str(tmp_path)))

    assert "SEC-WS-001" not in [result["id"] for result in report["results"]]
    assert all("WebSocket origin policy" not in line for line in report["evidence"]["limitations"])
    assert "WebSocket origin policy" not in report["scan"]["message"]


def test_security_scan_reports_incomplete_coverage_when_route_introspection_drifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # adapted: WebSocketOriginRuleTests.genuineFailuresAreSanitizedAnalysisErrorsNotCleanPolicies.
    def broken_entries(_self: FastApiIntrospector) -> Any:
        raise RuntimeError("framework internals changed")

    monkeypatch.setattr(FastApiIntrospector, "_entries", broken_entries)
    report = _scan(client_for(FastAPI(), state_dir=str(tmp_path)))

    assert report["evidence"]["coverageComplete"] is False
    assert report["scan"]["status"] != "SCANNED"


def test_get_renders_the_last_scan(tmp_path: Path):
    client = client_for(state_dir=str(tmp_path))
    before = client.get(API).json().get("scan", {}).get("status")
    scanned = _scan(client)
    after = client.get(API).json()
    assert before == "NOT_SCANNED"
    assert after["scan"]["scannedAt"] == scanned["scan"]["scannedAt"]


def test_violations_page_counts_the_rule_after_scan(tmp_path: Path):
    # supersedes test_violations_page_after_scan (red 0f50d8e read a key the page DTO does not have)
    client = client_for(state_dir=str(tmp_path))
    scan_id = _scan(client)["violationDetails"]["scanId"]
    response = client.get(f"{API}/rules/SEC-CORS-002/violations", params={"scanId": scan_id})
    assert response.status_code == 200
    assert response.json()["violationCount"] == 1


def test_get_after_scan_opens_no_source_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # ported: SecurityScannerTests.initialReportDoesNotInspectConfigurationBeforeExplicitScan (and after a scan).
    # Supersedes red 0f50d8e, which also counted the dismissal store's own state file (re-read on every render by
    # the shared advisor core): the GET reads no app source, lists no directory and runs no introspection.
    package = _source_package(tmp_path, monkeypatch, "getapp")
    client = client_for(state_dir=str(tmp_path / "state"), app_package="getapp")
    scan_id = _scan(client)["violationDetails"]["scanId"]
    root = os.path.realpath(package)
    touched: list[str] = []

    def spy(name: str, original: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            target = args[0] if args else None
            if name in ("scandir", "security_model", "security_facts"):
                touched.append(name)
            elif isinstance(target, str | os.PathLike):
                path = os.path.realpath(os.fspath(target))  # pyright: ignore[reportUnknownArgumentType]
                if os.path.commonpath([path, root]) == root or path.endswith(".py"):
                    touched.append(f"{name} {path}")
            return original(*args, **kwargs)

        return call

    for owner, attr in ((builtins, "open"), (io, "open"), (tokenize, "open"), (os, "scandir")):
        monkeypatch.setattr(owner, attr, spy(attr, getattr(owner, attr)))
    for attr in ("security_model", "security_facts"):
        monkeypatch.setattr(FastApiIntrospector, attr, spy(attr, getattr(FastApiIntrospector, attr)))
    statuses = [
        client.get(API).status_code,
        client.get(f"{API}/rules/SEC-CORS-002/violations", params={"scanId": scan_id}).status_code,
    ]
    assert statuses == [200, 200]
    assert touched == []


def _source_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "settings.py").write_text("import os" + chr(10), encoding="utf-8")
    module = ModuleType(name)
    module.__file__ = str(package / "__init__.py")
    module.__path__ = [str(package)]
    monkeypatch.setitem(sys.modules, name, module)
    return package


def test_scan_reads_only_app_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sharpit.engine import appsource

    monkeypatch.setattr(appsource, "find_project_root", lambda *args, **kwargs: None)
    package = tmp_path / "shopapp"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "settings.py").write_text('import os\nKEY = os.getenv("SECRET_KEY", "dev")\n', encoding="utf-8")
    module = ModuleType("shopapp")
    module.__file__ = str(package / "__init__.py")
    module.__path__ = [str(package)]
    monkeypatch.setitem(sys.modules, "shopapp", module)
    state = tmp_path / "state"
    client = client_for(state_dir=str(state), app_package="shopapp")
    read: list[str] = []

    def spy(original: Any) -> Any:
        def call(file: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, str | os.PathLike):
                read.append(os.path.realpath(os.fspath(file)))  # pyright: ignore[reportUnknownArgumentType]
            return original(file, *args, **kwargs)

        return call

    for owner, attr in ((builtins, "open"), (io, "open"), (tokenize, "open"), (os, "scandir")):
        monkeypatch.setattr(owner, attr, spy(getattr(owner, attr)))
    response = client.post(f"{API}/scan")
    root = os.path.realpath(package)
    outside = [p for p in read if os.path.commonpath([p, root]) != root and not p.startswith(os.path.realpath(state))]
    assert response.status_code == 200
    assert os.path.join(root, "settings.py") in read
    assert outside == []


def test_read_only_blocks_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # WAVE-B §2: read-only blocks the scan; GET and violations stay open
    global_client = client_for(state_dir=str(tmp_path / "a"), read_only=True)
    monkeypatch.setenv("SHARPIT_PANELS_SECURITY_READ_ONLY", "true")
    panel_client = client_for(state_dir=str(tmp_path / "b"))
    statuses = [
        global_client.post(f"{API}/scan").status_code,
        panel_client.post(f"{API}/scan").status_code,
        panel_client.get(API).status_code,
    ]
    assert statuses == [403, 403, 200]


def test_mcp_tools_list_has_only_get(tmp_path: Path):
    tools = _mcp(client_for(state_dir=str(tmp_path)), "tools/list")["result"]["tools"]
    # the security advisor's own tools; fastapi-security and security-logs pin theirs in their own tests
    advisor = ("fastapi", "security_log")
    names = sorted(t["name"] for t in tools if "security" in t["name"] and not any(n in t["name"] for n in advisor))
    assert names == ["get_security_report", "get_security_rule_violations"]


def test_mcp_report_and_violations(tmp_path: Path):
    client = client_for(state_dir=str(tmp_path))
    scan_id = _scan(client)["violationDetails"]["scanId"]
    report = _mcp(client, "tools/call", {"name": "get_security_report", "arguments": {}})
    page = _mcp(
        client,
        "tools/call",
        {"name": "get_security_rule_violations", "arguments": {"id": "SEC-CORS-002", "scanId": scan_id}},
    )
    assert "SEC-CORS-002" in report["result"]["content"][0]["text"]
    assert page["result"].get("isError") is not True


def test_cli_scan_tool(tmp_path: Path):
    response = client_for(state_dir=str(tmp_path)).post("/sharpit/api/cli/tools/security_scan", json={})
    assert response.status_code == 200
    assert "SEC-CORS-002" in response.text


def test_the_shared_trap_sweep_reaches_the_security_surfaces():
    # PLAN.md Review Focus 4: test_introspection_trap.py runs the sweep once over every lane's surfaces
    # (trap_surfaces_*.py); this lane only proves its surfaces are among them, not a second identical sweep.
    path = Path(__file__).parent / "test_introspection_trap.py"
    spec = importlib.util.spec_from_file_location("_trap_for_security", path)
    assert spec is not None
    assert spec.loader is not None
    trap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trap)
    assert "/sharpit/api/security" in get_paths()  # the route is mounted, so the sweep really reaches it
    assert "/sharpit/api/security" in trap.GET_PATHS
    assert "get_security_report" in trap.MCP_TOOLS
    assert "security_scan" in trap.CLI_TOOLS


class _HandWrapper:
    """A pure-ASGI wrapper written by hand (no Starlette middleware base); R-fastapi-security council follow-ups."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)


def test_host_route_behind_hand_written_wrapper_is_classified(tmp_path: Path):
    from fastapi.security import HTTPBearer
    from starlette.routing import Host

    from fastapi import Depends

    app = FastAPI()
    app.get("/me", dependencies=[Depends(HTTPBearer())])(lambda: "me")
    sub = FastAPI()
    sub.post("/orders")(lambda: "created")
    app.router.routes.append(Host("api.example.com", app=_HandWrapper(sub)))
    client = client_for(app, state_dir=str(tmp_path))
    scanned = _scan(client)
    assert scanned["analysisErrors"] == []
    # the wrapper hides the sub-app's routes: reported as unobserved (PARTIAL), never claimed secured or public
    assert "Mounted application at / has no inspectable routes." in scanned["evidence"]["limitations"]


def test_hand_written_wrapper_around_static_files_is_served_as_is(tmp_path: Path):
    from starlette.routing import Mount
    from starlette.staticfiles import StaticFiles

    app = FastAPI()
    app.get("/ping")(lambda: "pong")
    app.router.routes.append(Mount("/static", app=_HandWrapper(StaticFiles(directory=str(tmp_path)))))
    client = client_for(app, state_dir=str(tmp_path / "state"))
    scanned = _scan(client)
    assert scanned["analysisErrors"] == []
    # served as is, never opaque: an opaque row would hide the blanket permit-all finding
    assert "SEC-AUTHZ-002" in [r["id"] for r in scanned["results"]]


def test_security_scan_evaluates_static_rule_with_temp_project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Hermetic security scan: evaluates SEC-STATIC-001 against a temp project root without touching sharpit repo."""
    proj = tmp_path / "hermetic_project"
    pkg = proj / "hermetic_app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (proj / "pyproject.toml").write_text('[project]\nname = "hermetic"\n', encoding="utf-8")

    mod = ModuleType("hermetic_app")
    mod.__file__ = str(pkg / "__init__.py")
    mod.__path__ = [str(pkg)]
    monkeypatch.setitem(sys.modules, "hermetic_app", mod)

    client = client_for(state_dir=str(tmp_path / "state"), app_package="hermetic_app")
    scanned = _scan(client)
    assert scanned["analysisErrors"] == []
    assert "SEC-STATIC-001" in [r["id"] for r in scanned["results"]]
