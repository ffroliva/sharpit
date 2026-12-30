"""Spec §7.6 guard matrix, the inactive 404 matrix, forwarded-header spoofing and no-side-effects on every GET.

Each row is (path x peer x headers -> status) over a real ``install()``; the rulings in force are rows too: any
forwarded header voids the loopback and container-gateway grants, duplicate Host/Origin/Sec-Fetch-Site get 403, a
cross-site top-level navigation to the shell gets 403.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import secrets
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
from examples.fastapi_sample.app import create_app
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import safety
from conftest import _PATH_PARAMS, SideEffectGuard, _snapshot, get_paths
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.guard import (
    AUTHENTICATION_REQUIRED_MESSAGE,
    MESSAGE_CROSS_SITE,
    MESSAGE_DISALLOWED_HOST,
    MESSAGE_FORWARDED_SOURCE,
    MESSAGE_NON_LOOPBACK_SOURCE,
    PANEL_ACCESS_DENIED,
    SESSION_COOKIE,
)
from sharpit.engine.mcp import DISABLED_MESSAGE
from sharpit.engine.panels import PANELS, disabled_reason, read_only_reason
from sharpit.engine.sqltext import Dialect
from sharpit.engine.sqltext.identity import KEY_BYTES, KEY_NAME
from sharpit.engine.tools import TOOLS, rest_api_service
from sharpit.fastapi.adapter import GuardMiddleware, SharpitHandle
from state_files import state_files

LOCAL = ("127.0.0.1", 50000)
GROUP_ID = "0123456789abcdef"  # conftest._PATH_PARAMS["id"]
REMOTE = ("10.0.0.5", 50000)
GATEWAY = "172.17.0.1"
TOKEN = "matrix-token"
EVIL = "http://evil.example"
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
REMOTE_ACCESS = {"allow_non_localhost": True, "authentication_token": TOKEN}
FORWARDED = ({"Forwarded": "for=127.0.0.1"}, {"X-Forwarded-For": "127.0.0.1"}, {"X-Real-IP": "127.0.0.1"})

# (row, method, path, status once the guard lets it through, token required) -- spec §7.6, one entry per path class
ROWS = [
    ("bare", "GET", "/sharpit", 307, False),
    ("shell", "GET", "/sharpit/", 200, False),
    ("asset", "GET", "/sharpit/assets/app.js", 404, False),  # no built assets yet: the sub-app's own JSON 404
    ("session", "POST", "/sharpit/api/auth/session", 204, True),
    ("panels", "GET", "/sharpit/api/panels", 200, True),
    ("overview", "GET", "/sharpit/api/overview", 200, True),
    ("cli", "GET", "/sharpit/api/cli", 200, True),
    ("config", "GET", "/sharpit/api/config", 200, True),
    ("mappings", "GET", "/sharpit/api/mappings/flat", 200, True),
    ("loggers", "GET", "/sharpit/api/loggers", 200, True),
    ("beans", "GET", "/sharpit/api/beans", 200, True),
    ("http-exchanges", "GET", "/sharpit/api/http-exchanges", 200, True),
    ("exceptions", "GET", "/sharpit/api/exceptions", 200, True),
    ("exceptions-stream", "GET", "/sharpit/api/exceptions/stream", 200, True),
    ("exceptions-detail", "GET", f"/sharpit/api/exceptions/{GROUP_ID}", 404, True),  # no such group
    ("sql-trace", "GET", "/sharpit/api/sql-trace", 200, True),
    ("sql-trace-stream", "GET", "/sharpit/api/sql-trace/stream", 200, True),
    ("activity", "GET", "/sharpit/api/activity", 200, True),
    ("activity-stream", "GET", "/sharpit/api/activity/stream", 200, True),
    ("activity-request", "GET", f"/sharpit/api/activity/request/{GROUP_ID}", 200, True),  # available: false
    ("activity-request-journal", "GET", f"/sharpit/api/activity/request/{GROUP_ID}/journal", 200, True),
    ("alembic", "GET", "/sharpit/api/alembic/migrations", 200, True),
    ("health", "GET", "/sharpit/api/health", 200, True),
    ("pools", "GET", "/sharpit/api/database-connection-pools/pools", 200, True),
    ("pool-snapshot", "GET", "/sharpit/api/database-connection-pools/pools/nope/snapshot", 404, True),  # unknown name
    ("pool-sizing", "GET", "/sharpit/api/database-connection-pools/sizing", 200, True),
    ("threads", "GET", "/sharpit/api/threads", 200, True),
    ("live-memory-footprint", "GET", "/sharpit/api/live-memory/footprint", 200, True),
    ("log-tail", "GET", "/sharpit/api/log-tail/recent", 200, True),
    ("log-tail-stream", "GET", "/sharpit/api/log-tail/stream", 200, True),
    ("vulnerabilities", "GET", "/sharpit/api/vulnerabilities", 200, True),
    ("vulnerability-triage-post", "POST", "/sharpit/api/vulnerabilities/triage", 400, True),
    ("vulnerability-triage-delete", "DELETE", "/sharpit/api/vulnerabilities/triage", 415, True),
    ("rest-api", "GET", "/sharpit/api/rest-api", 200, True),
    ("rest-api-violations", "GET", "/sharpit/api/rest-api/rules/RAPI-MAP-001/violations", 400, True),  # no scanId
    ("rest-api-error-contract", "GET", "/sharpit/api/rest-api/error-contract", 200, True),
    ("mcp-server", "GET", "/sharpit/api/mcp-server", 200, True),
    ("dismissed-rules", "GET", "/sharpit/api/dismissed-rules", 200, True),
    ("dismissed-findings", "GET", "/sharpit/api/dismissed-findings", 200, True),
    ("mcp", "POST", "/sharpit/api/mcp", 200, True),
    ("http-exchanges-routes", "GET", "/sharpit/api/http-exchanges/routes", 200, True),
    ("exceptions-caught", "GET", "/sharpit/api/exceptions/caught", 200, True),
    ("activity-journal", "GET", "/sharpit/api/activity/journal", 200, True),
    ("activity-resources", "GET", "/sharpit/api/activity/resources", 200, True),
]

# (variant, peer, headers, remote access on?, outcome): "ok" = the row's status, "token" = 401 if the row needs a
# token else ok, or an int status / guard message
NAVIGATE = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
VARIANTS: list[tuple[str, tuple[str, int], dict[str, str], bool, str]] = [
    ("local", LOCAL, {}, False, "ok"),
    ("local-same-origin", LOCAL, {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}, False, "ok"),
    ("local-foreign-host", LOCAL, {"Host": "evil.example"}, False, MESSAGE_DISALLOWED_HOST),
    ("local-malformed-host", LOCAL, {"Host": "local host"}, False, MESSAGE_DISALLOWED_HOST),
    ("local-cross-origin", LOCAL, {"Origin": EVIL}, False, MESSAGE_CROSS_SITE),
    ("local-null-origin", LOCAL, {"Origin": "null"}, False, MESSAGE_CROSS_SITE),
    ("local-cross-site-navigation", LOCAL, NAVIGATE, False, MESSAGE_CROSS_SITE),
    *((f"local-{next(iter(h)).lower()}", LOCAL, h, False, MESSAGE_FORWARDED_SOURCE) for h in FORWARDED),
    ("remote-forwarded", REMOTE, {"X-Forwarded-For": "127.0.0.1"}, False, MESSAGE_FORWARDED_SOURCE),
    ("remote", REMOTE, {}, False, MESSAGE_NON_LOOPBACK_SOURCE),
    ("remote-bearer-without-remote-access", REMOTE, {"Authorization": f"Bearer {TOKEN}"}, False, "403-source"),
    ("remote-no-token", REMOTE, {}, True, "token"),
    ("remote-wrong-bearer", REMOTE, {"Authorization": "Bearer nope"}, True, "token"),
    ("remote-bearer", REMOTE, {"Authorization": f"Bearer {TOKEN}"}, True, "ok"),
    ("remote-cookie", REMOTE, {"Cookie": f"{SESSION_COOKIE}={TOKEN}"}, True, "ok"),
    ("remote-bearer-cross-origin", REMOTE, {"Authorization": f"Bearer {TOKEN}", "Origin": EVIL}, True, "403-cross"),
    ("local-xff-remote-access", LOCAL, {"X-Forwarded-For": "127.0.0.1"}, True, "token"),
    # Task P1 (stricter than BootUI, spec §14): on API paths a present Origin must be the request's own origin,
    # scheme + host + port; the shell and assets keep the host-only check (ruling 58)
    ("local-other-port-origin", LOCAL, {"Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"}, False,
     "403-cross-api"),
    ("local-other-scheme-origin", LOCAL, {"Origin": "https://localhost"}, False, "403-cross-api"),
    ("local-same-origin-default-port", LOCAL, {"Origin": "http://localhost:80"}, False, "ok"),
    ("remote-bearer-other-port-origin", REMOTE, {"Authorization": f"Bearer {TOKEN}", "Origin": "http://localhost:3000"},
     True, "403-cross-api"),
]  # fmt: skip
_OUTCOME_ALIASES = {"403-source": MESSAGE_NON_LOOPBACK_SOURCE, "403-cross": MESSAGE_CROSS_SITE}


@functools.cache
def _app(remote_access: bool) -> FastAPI:
    app = FastAPI(title="matrix")
    # streams end after 0.05 s instead of 3 s, so the stream row costs no more than any other
    install(app, enabled="ON", show_banner=False, stream_max_seconds=0.05, **(REMOTE_ACCESS if remote_access else {}))
    return app


def _client(app: Any, peer: tuple[str, int] = LOCAL) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=peer, follow_redirects=False)


def _send(client: TestClient, method: str, path: str, headers: dict[str, str]) -> Any:
    return client.request(method, path, headers=headers, json=PING if method == "POST" else None)


@pytest.fixture(scope="module")
def matrix_client() -> Iterator[Callable[[bool, tuple[str, int]], TestClient]]:
    """One entered client per (remote access, peer): TestClient starts a thread per request outside ``with``, which
    dominates the 1000 matrix rows on Windows. Each request still starts with an empty cookie jar."""
    with ExitStack() as stack:
        clients: dict[tuple[bool, tuple[str, int]], TestClient] = {}

        def get(remote_access: bool, peer: tuple[str, int]) -> TestClient:
            key = (remote_access, peer)
            if key not in clients:
                clients[key] = stack.enter_context(_client(_app(remote_access), peer))
            clients[key].cookies.clear()
            return clients[key]

        yield get


@pytest.mark.parametrize(
    ("variant", "peer", "headers", "remote_access", "outcome"), VARIANTS, ids=[v[0] for v in VARIANTS]
)
@pytest.mark.parametrize(("row", "method", "path", "ok", "needs_token"), ROWS, ids=[r[0] for r in ROWS])
def test_guard_matrix(
    row: str,
    method: str,
    path: str,
    ok: int,
    needs_token: bool,
    variant: str,
    peer: tuple[str, int],
    headers: dict[str, str],
    remote_access: bool,
    outcome: str,
    matrix_client: Callable[[bool, tuple[str, int]], TestClient],
):
    resp = _send(matrix_client(remote_access, peer), method, path, headers)
    outcome = _OUTCOME_ALIASES.get(outcome, outcome)
    if outcome == "403-cross-api":  # every API row needs a token, so needs_token is "is an API path"
        outcome = MESSAGE_CROSS_SITE if needs_token else "ok"
    if outcome == "token":
        outcome = "401" if needs_token else "ok"
    if outcome == "ok":
        assert resp.status_code == ok, resp.text
    elif outcome == "401":
        assert (resp.status_code, resp.json()) == (401, {"error": AUTHENTICATION_REQUIRED_MESSAGE})
        assert resp.headers["www-authenticate"] == 'Bearer realm="sharpit"'
    else:
        assert (resp.status_code, resp.json()) == (403, {"error": outcome})
    assert resp.headers["x-content-type-options"] == "nosniff"  # security headers on denials and successes alike


def test_mcp_switch_is_the_only_gate_on_mcp():
    # §7.6: {api}/mcp has no panel gate; MCP off is an in-band JSON-RPC error, not a guard 403
    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        read_only=True,
        panels={p.id: {"enabled": False} for p in PANELS if p.implemented},
    )
    resp = _client(app).post("/sharpit/api/mcp", json=PING)
    assert resp.status_code == 200
    assert resp.json() == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": DISABLED_MESSAGE}}
    on = FastAPI()
    install(on, enabled="ON", show_banner=False, read_only=True, mcp_enabled="ON")
    assert _client(on).post("/sharpit/api/mcp", json=PING).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}


def _panel_denied(panel: str, reason: str) -> dict[str, str]:
    return {"error": PANEL_ACCESS_DENIED, "panel": panel, "reason": reason}


def _panel_routes(prefix: str) -> list[tuple[str, str]]:
    """The prefix itself (GET) plus every ROWS, WRITES and lane route under it, stream routes included."""
    base = f"/sharpit/api{prefix}"
    known = [(r[1], r[2]) for r in ROWS] + [(w[1], w[2]) for w in ALL_WRITES] + [("GET", p) for p in LANE_GETS]
    return sorted({("GET", base), *((m, p) for m, p in known if p == base or p.startswith(base + "/"))})


# an unimplemented 0.4 panel has no routes at all (404): tests/test_surface_05.py covers it
GATED = [(p.id, p.api_prefix) for p in PANELS if p.api_prefix and p.implemented]


@pytest.mark.parametrize(("panel", "prefix"), GATED, ids=[g[0] for g in GATED])
def test_disabled_panel_denies_its_endpoints(panel: str, prefix: str):
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, panels={panel: {"enabled": False}})
    with _client(app) as client:
        for method, path in _panel_routes(prefix):
            resp = client.request(method, path, json={} if method == "POST" else None)
            assert (resp.status_code, resp.json()) == (403, _panel_denied(panel, disabled_reason(panel))), (
                method,
                path,
            )


# 0.2.0 MCP tools and their panels; each task adds the tools it builds
PANEL_TOOLS = [
    ("get_http_exchanges", "http-exchanges", {}),
    ("get_log_tail", "log-tail", {}),
    ("get_exceptions", "exceptions", {}),
    ("get_exception_detail", "exceptions", {"id": GROUP_ID}),
    ("get_sql_traces", "sql-trace", {}),
    ("get_live_activity", "activity", {}),
    ("get_alembic_migrations", "alembic", {}),
    ("get_health", "health", {}),
    ("get_database_connection_pools", "database-connection-pools", {}),
    ("get_database_connection_pool_sizing", "database-connection-pools", {}),
    ("get_threads", "threads", {}),
    ("get_rest_api_report", "rest-api", {}),
    ("get_rest_api_rule_violations", "rest-api", {"id": "RAPI-MAP-001", "scanId": "x"}),
]


@pytest.mark.parametrize(("tool", "panel", "arguments"), PANEL_TOOLS, ids=[t[0] for t in PANEL_TOOLS])
def test_disabled_panel_mcp_tool_refused(tool: str, panel: str, arguments: dict[str, Any]):
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, mcp_enabled="ON", panels={panel: {"enabled": False}})
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    result = _client(app).post("/sharpit/api/mcp", json=call).json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"] == disabled_reason(panel)


# spec §7.4: a disabled source panel x every activity route and get_live_activity (what the source must not show)
ACTIVITY_SOURCES = [
    ("http-exchanges", None, None),
    ("exceptions", "exceptions", "EXCEPTION"),
    ("sql-trace", "sql", "SQL"),
]


@pytest.mark.parametrize(("panel", "source", "row_type"), ACTIVITY_SOURCES, ids=[s[0] for s in ACTIVITY_SOURCES])
def test_disabled_source_activity_routes(panel: str, source: str | None, row_type: str | None):
    app = FastAPI()
    app.get("/host", response_model=None)(lambda: {"secret": "x"})
    install(app, enabled="ON", show_banner=False, mcp_enabled="ON", stream_max_seconds=0.05,
            panels={panel: {"enabled": False}})  # fmt: skip
    with _client(app) as client:
        client.get("/host", headers={"x-api-key": "k"})
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_live_activity", "arguments": {}},
        }
        reports = [
            client.get("/sharpit/api/activity").json(),
            client.post("/sharpit/api/mcp", json=call).json()["result"],
        ]
        reports[1] = reports[1]["structuredContent"]
        for report in reports:
            assert source not in report["sources"]
            assert row_type not in report["typeCounts"]
        if (
            panel == "http-exchanges"
        ):  # the journal feed (the default) gates http rows by their panel; the buffers keep them
            assert ["REQUEST" in report["typeCounts"] for report in reports] == [False, False]
            reports[0] = client.get("/sharpit/api/activity", params={"source": "buffers"}).json()
        rid = next(e["id"] for e in reports[0]["entries"] if e["type"] == "REQUEST")
        profile = client.get(f"/sharpit/api/activity/request/{rid}").json()
        assert profile["available"] is True
        if panel == "http-exchanges":
            assert (profile["request"]["requestHeaders"], profile["request"]["responseHeaders"]) == ([], [])
        if panel == "exceptions":
            assert profile["exceptions"] == []
        if panel == "sql-trace":
            assert (profile["sql"], profile["sqlGroups"]) == ([], [])
        assert client.get("/sharpit/api/activity/stream").status_code == 200


def test_ungated_paths_ignore_panel_flags():
    # §7.6: panels, overview and cli carry no panel gate (the overview and cli panels have no API prefix)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, panels={p.id: {"enabled": False} for p in PANELS if p.implemented})
    with _client(app) as client:
        for path in ("/sharpit/api/panels", "/sharpit/api/overview", "/sharpit/api/cli", "/sharpit/"):
            assert client.get(path).status_code == 200, path


# (panel, method, path, body): every state-changing panel route (test_write_route_table_is_complete keeps it whole)
WRITES = [
    ("config", "POST", "/sharpit/api/config/overrides", {"name": "MATRIX_KEY", "value": "x"}),
    ("config", "DELETE", "/sharpit/api/config/overrides/sharpit.matrix", None),
    ("loggers", "POST", "/sharpit/api/loggers/sharpit.matrix", {"level": "DEBUG"}),
    ("vulnerabilities", "POST", "/sharpit/api/vulnerabilities/scan", None),
    (
        "vulnerabilities",
        "POST",
        "/sharpit/api/vulnerabilities/triage",
        {"key": "CVE-2026-0001::pypi:requests", "state": "CONFIRMED"},
    ),
    ("vulnerabilities", "DELETE", "/sharpit/api/vulnerabilities/triage", {"key": "CVE-2026-0001::pypi:requests"}),
    ("mcp-server", "POST", "/sharpit/api/mcp-server/toggle", {"enabled": True}),
    ("activity", "POST", "/sharpit/api/activity/journal/clear", {"confirm": True}),
    ("exceptions", "DELETE", "/sharpit/api/exceptions", None),
    ("exceptions", "POST", f"/sharpit/api/exceptions/{GROUP_ID}/status", {"status": "RESOLVED"}),
    ("sql-trace", "POST", "/sharpit/api/sql-trace/clear", None),
    ("sql-trace", "POST", "/sharpit/api/sql-trace/recording", {"enabled": False}),
    ("alembic", "POST", "/sharpit/api/alembic/refresh", None),
    ("alembic", "POST", "/sharpit/api/alembic/migrate", {"confirm": True}),
    ("alembic", "POST", "/sharpit/api/alembic/clean", {"confirm": True}),
    ("health", "POST", "/sharpit/api/health/check", None),
    ("rest-api", "POST", "/sharpit/api/rest-api/scan", None),
    ("http-probe", "POST", "/sharpit/api/http-probe", {"method": "GET", "path": "/owners"}),
    ("live-memory", "POST", "/sharpit/api/live-memory/footprint", {"enabled": True}),
]
# Not panel actions: the session login, MCP and CLI (own switches); dismissed-rules is gated by the global flag and the
# rule's owning panel under its own subject (test_dismissed_rules_obey_global_and_owning_panel_read_only and
# test_dismissals_per_panel_gate), so it has no row here.
_NOT_PANEL_WRITES = ("/api/auth/session", "/api/mcp", "/api/cli/", "/api/dismissed-rules/", "/api/dismissed-findings")
# implemented panels' rows from tests/safety/test_<lane>_safety.py feed the same sweeps as the base rows
LANES = safety.load()
PATH_PARAMS = dict(_PATH_PARAMS)  # base samples; each lane's PATH_PARAMS stay on its own rows
ALL_WRITES = safety.write_cases(WRITES, LANES, PATH_PARAMS)
LANE_GETS = safety.get_rows(LANES, PATH_PARAMS)


def _seed_state_dir(tmp_path_factory: pytest.TempPathFactory, state_files: dict[str, bytes], prefix: str) -> Path:
    state_dir = tmp_path_factory.mktemp(prefix)
    for name, content in (state_files | {KEY_NAME: secrets.token_bytes(KEY_BYTES)}).items():
        (state_dir / name).write_bytes(content)
    return state_dir


ReadOnlyFactory = Callable[[str, str, SideEffectGuard], TestClient]
_ACTIVE_READ_ONLY: ReadOnlyFactory | None = None


@pytest.fixture(scope="module")
def _sweep_cwd(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Run no_side_effects sweeps in an empty cwd so each test does not walk the checkout twice; verify the checkout
    once around the module."""
    repo_root = Path.cwd()
    before = _snapshot(repo_root)
    cwd = tmp_path_factory.mktemp("sharpit-cwd")
    os.chdir(cwd)
    try:
        yield cwd
    finally:
        os.chdir(repo_root)
        after = _snapshot(repo_root)
        changed = [p for p in sorted(before.keys() | after.keys()) if before.get(p, "absent") != after.get(p, "absent")]
        assert not changed, f"checkout changed during safety matrix: {changed}"


@pytest.fixture(scope="module")
def read_only_client(
    tmp_path_factory: pytest.TempPathFactory, _state_files: dict[str, bytes], _sweep_cwd: Path
) -> Iterator[ReadOnlyFactory]:
    """One entered read-only app per (scope, panel) so 76 action-denial cases share one global and one per-panel app."""
    global _ACTIVE_READ_ONLY
    with ExitStack() as stack:
        clients: dict[tuple[str, str | None], tuple[TestClient, Path]] = {}

        def get(scope: str, panel: str, guard: SideEffectGuard) -> TestClient:
            key = (scope, None if scope == "global" else panel)
            if key not in clients:
                guard.unblock_network()
                state_dir = _seed_state_dir(tmp_path_factory, _state_files, f"sharpit-ro-{scope}")
                options: dict[str, Any] = (
                    {"read_only": True} if scope == "global" else {"panels": {panel: {"read_only": True}}}
                )
                app = FastAPI()
                install(app, enabled="ON", show_banner=False, state_dir=str(state_dir), **options)
                client = stack.enter_context(_client(app))
                guard.rebaseline(files=False)
                guard.block_network()
                clients[key] = (client, state_dir)
            client, state_dir = clients[key]
            guard.watch_state_dir(state_dir)
            return client

        previous = _ACTIVE_READ_ONLY
        _ACTIVE_READ_ONLY = get
        try:
            yield get
        finally:
            _ACTIVE_READ_ONLY = previous


@pytest.mark.usefixtures("read_only_client")
@pytest.mark.parametrize("scope", ["global", "panel"])
@pytest.mark.parametrize(("panel", "method", "path", "body"), ALL_WRITES, ids=[f"{w[0]}-{w[1]}" for w in ALL_WRITES])
def test_read_only_denies_panel_actions(
    no_side_effects: SideEffectGuard,
    panel: str,
    method: str,
    path: str,
    body: Any,
    scope: str,
):
    if _ACTIVE_READ_ONLY is not None:
        resp = _ACTIVE_READ_ONLY(scope, panel, no_side_effects).request(method, path, json=body)
    else:
        no_side_effects.unblock_network()  # the Windows Proactor loop TestClient starts connects a self-pipe socketpair
        options: dict[str, Any] = {"read_only": True} if scope == "global" else {"panels": {panel: {"read_only": True}}}
        app = FastAPI()
        install(app, enabled="ON", show_banner=False, state_dir=str(no_side_effects.state_dir), **options)
        with _client(app) as client:
            no_side_effects.block_network()
            resp = client.request(method, path, json=body)
    env = panel.upper().replace("-", "_")
    reason = (
        "sharpit is read-only via SHARPIT_READ_ONLY=true"
        if scope == "global"
        else f"Panel is read-only via SHARPIT_PANELS_{env}_READ_ONLY=true"
    )
    assert (resp.status_code, resp.json()) == (403, _panel_denied(panel, reason))


def test_probe_tag_is_refused_before_other_guard_rules():
    app = FastAPI()
    installed = install(app, enabled="ON", show_banner=False, allow_non_localhost=True, read_only=True)
    try:
        middleware = GuardMiddleware(app, installed.context)
        denial = middleware._decide(
            {
                "type": "http",
                "method": "POST",
                "scheme": "http",
                "path": "/sharpit/api/http-probe",
                "root_path": "/sharpit",
                "headers": [(b"host", b"evil.example"), (b"origin", b"http://evil.example")],
                "client": REMOTE,
                "extensions": {"sharpit.probe": True},
            }
        )
        assert denial is not None
        assert (denial.status, denial.body) == (403, {"error": "sharpit refused an internal probe request."})
    finally:
        installed.uninstall_capture()


def test_write_route_table_is_complete():
    def shape(path: str) -> str:  # a concrete WRITES path back to its route's format
        return path.replace(GROUP_ID, "{id}").replace("sharpit.matrix", "{name}")

    live = safety.live_write_routes(create_app(show_banner=False), _NOT_PANEL_WRITES)
    assert LANES.invalid == ()
    assert live == {(w[1], shape(w[2])) for w in WRITES} | safety.write_rows(LANES), LANES.unimportable


def _seed_exceptions(handle: SharpitHandle) -> Callable[[], object]:
    """Record one exception (when the panel has a store) and return a probe of the store's state."""
    store = handle.context.capture.exceptions
    if store is None:
        return lambda: None
    try:
        raise RuntimeError("seeded")
    except RuntimeError as exc:
        store.record(exc, "log", None, "test")
    return lambda: store.report()["totalExceptions"]


def _seed_rest_api(handle: SharpitHandle) -> Callable[[], object]:
    """The cached REST API report's scan status: a refused scan leaves it NOT_SCANNED."""
    return lambda: rest_api_service(handle.context).report()["scan"]["status"]


def _seed_sql_trace(handle: SharpitHandle) -> Callable[[], object]:
    """Record one statement (when tracing is on) and return a probe of the recorder's state."""
    recorder = handle.context.capture.sql_trace
    if recorder is None:
        return lambda: None
    recorder.record("select 1", duration_ns=1, thread="test", connection_id=None, dialect=Dialect.UNSUPPORTED)
    return lambda: (recorder.report([])["totalCaptured"], len(recorder.report([])["entries"]), recorder.recording)


def _no_seed(_handle: SharpitHandle) -> Callable[[], object]:
    """A lane-declared action: no state to seed; the 403 and the MCP listing are what is checked."""
    return lambda: None


Seed = Callable[[SharpitHandle], Callable[[], object]]
# CLI action tools: (tool, panel, seed returning a state probe). `pentest_scan` also has its BootUI MCP action;
# other actions are CLI-only. Each lane declares its CLI names in its safety file.
BASE_CLI_ACTIONS: list[tuple[str, str, Seed]] = [
    ("clear_exceptions", "exceptions", _seed_exceptions),
    ("clear_sql_traces", "sql-trace", _seed_sql_trace),
    ("pause_sql_trace_recording", "sql-trace", _seed_sql_trace),
    ("resume_sql_trace_recording", "sql-trace", _seed_sql_trace),
    ("rest_api_scan", "rest-api", _seed_rest_api),
    ("postgresql_read", "postgresql", _no_seed),  # its lane file predates CLI_ACTIONS
]


def cli_action_cases(lanes: safety.Lanes) -> list[tuple[str, str, Seed]]:
    lane_cases = [(tool, lane.panel, _no_seed) for lane in lanes.implemented for tool in lane.cli_actions]
    return [*BASE_CLI_ACTIONS, *lane_cases]


CLI_ACTIONS = cli_action_cases(LANES)
GATES: dict[str, Callable[[str], dict[str, Any]]] = {
    "panel-disabled": lambda panel: {"panels": {panel: {"enabled": False}}},
    "panel-read-only": lambda panel: {"panels": {panel: {"read_only": True}}},
    "global-read-only": lambda _panel: {"read_only": True},
}


@pytest.mark.parametrize("gate", list(GATES))
@pytest.mark.parametrize(("tool", "panel", "seed"), CLI_ACTIONS, ids=[a[0] for a in CLI_ACTIONS])
def test_cli_action_tools_gated(
    tool: str, panel: str, seed: Callable[[SharpitHandle], Callable[[], object]], gate: str
):
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, cli_enabled=True, mcp_enabled="ON", **GATES[gate](panel))
    try:
        probe = seed(handle)
        before = probe()
        with _client(app) as client:
            resp = client.post(f"/sharpit/api/cli/tools/{tool}", json={})
            if gate == "panel-disabled":
                reason = disabled_reason(panel)
            else:
                reason = read_only_reason(panel, gate == "global-read-only")
            assert (resp.status_code, resp.json()) == (403, {"error": reason})
            assert probe() == before
            listed = client.post("/sharpit/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
            names = [t["name"] for t in listed["result"]["tools"]]
            assert (tool == "pentest_scan") is (tool in names)
    finally:
        handle.uninstall_capture()


@pytest.mark.parametrize("gate", ["panel-disabled", "panel-read-only"])
def test_mcp_pentest_action_is_gated_before_host_invocation(gate: str) -> None:
    app = FastAPI()
    host_calls: list[str] = []

    @app.get("/__bootui_pentesting__/missing-resource")
    async def synthetic_probe():
        host_calls.append("GET")
        return {"status": "missing"}

    handle = install(app, enabled="ON", show_banner=False, mcp_enabled="ON", **GATES[gate]("pentesting"))
    try:
        response = _client(app).post(
            "/sharpit/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "pentest_scan", "arguments": {}},
            },
        )

        expected = disabled_reason("pentesting") if gate == "panel-disabled" else read_only_reason("pentesting", False)
        assert response.status_code == 200
        assert response.json()["result"]["isError"] is True
        assert response.json()["result"]["content"][0]["text"] == expected
        assert host_calls == []
    finally:
        handle.uninstall_capture()


def test_dismissed_rules_obey_global_and_owning_panel_read_only(tmp_path: Path):
    rule = "/sharpit/api/dismissed-rules/V-1%3A%3Apypi%3Awidget"
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, read_only=True, state_dir=str(tmp_path))
    installed = state_files(tmp_path)  # the identity key: install writes that, no request may write anything
    client = _client(app)
    assert client.get("/sharpit/api/dismissed-rules").status_code == 200
    for method in ("POST", "DELETE"):
        resp = client.request(method, rule)
        reason = "sharpit is read-only via SHARPIT_READ_ONLY=true"
        assert (resp.status_code, resp.json()) == (403, _panel_denied("dismissed-rules", reason))
    assert state_files(tmp_path) == installed
    panel_only = FastAPI()
    install(
        panel_only,
        enabled="ON",
        show_banner=False,
        state_dir=str(tmp_path),
        panels={"vulnerabilities": {"read_only": True}},
    )
    resp = _client(panel_only).post(rule)  # the owning panel's read-only flag covers its rules (spec §8)
    reason = "Panel is read-only via SHARPIT_PANELS_VULNERABILITIES_READ_ONLY=true"
    assert (resp.status_code, resp.json()) == (403, _panel_denied("dismissed-rules", reason))
    assert state_files(tmp_path) == installed


# (rule, owning panel): dismissals x per-panel enabled and read-only (spec §8, §14.2)
DISMISSALS = [("RAPI-MAP-001", "rest-api"), ("V-1%3A%3Apypi%3Awidget", "vulnerabilities")]


@pytest.mark.parametrize("gate", ["read-only", "disabled"])
@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize(("rule", "owner"), DISMISSALS, ids=[d[1] for d in DISMISSALS])
def test_dismissals_per_panel_gate(tmp_path: Path, rule: str, owner: str, method: str, gate: str):
    flags = {"read_only": True} if gate == "read-only" else {"enabled": False}
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, state_dir=str(tmp_path), panels={owner: flags})
    installed = state_files(tmp_path)
    with _client(app) as client:
        resp = client.request(method, f"/sharpit/api/dismissed-rules/{rule}")
        reason = read_only_reason(owner, False) if gate == "read-only" else disabled_reason(owner)
        assert (resp.status_code, resp.json()) == (403, _panel_denied("dismissed-rules", reason))
        assert state_files(tmp_path) == installed
        other = next(r for r, o in DISMISSALS if o != owner)
        assert client.request(method, f"/sharpit/api/dismissed-rules/{other}").status_code == 200


# --- Origin from another local port: browser "simple" requests (text/plain, no preflight) must not mutate -------


MUTATIONS = [
    ("/sharpit/api/mcp-server/toggle", b""),
    ("/sharpit/api/loggers/matrix.origin.probe", b'{"level": "DEBUG"}'),
    ("/sharpit/api/dismissed-rules/V-1%3A%3Apypi%3Awidget", b""),
]


@pytest.mark.parametrize(("path", "body"), MUTATIONS, ids=["mcp-server-toggle", "loggers", "dismissed-rules"])
def test_other_local_port_cannot_mutate(tmp_path: Path, path: str, body: bytes):
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, state_dir=str(tmp_path))
    installed = state_files(tmp_path)
    plain = {"Content-Type": "text/plain"}
    other_port = {**plain, "Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"}
    with _client(app) as client:
        resp = client.post(path, content=body, headers=other_port)
        assert (resp.status_code, resp.json()) == (403, {"error": MESSAGE_CROSS_SITE})
        assert state_files(tmp_path) == installed  # no dismissal written
        assert logging.getLogger("matrix.origin.probe").level == logging.NOTSET
        assert client.get("/sharpit/api/mcp-server").json()["enabled"] is False
        # the page's own origin, and a client that sends no Origin (curl, the CLI, MCP clients), still work
        assert client.post(path, content=body, headers={**plain, "Origin": "http://localhost"}).status_code == 200
        assert client.post(path, content=body, headers=plain).status_code == 200
    logging.getLogger("matrix.origin.probe").setLevel(logging.NOTSET)


# --- container gateway: trusted until a forwarded header appears ------------------------------------------------


@pytest.mark.parametrize(("headers", "status"), [({}, 200), *((h, 403) for h in FORWARDED)])
def test_container_gateway_grant_voided_by_forwarded_headers(headers: dict[str, str], status: int):
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, trust_container_gateway="ON")
    assert handle.context.lazy("gateway", lambda: GATEWAY) == GATEWAY
    resp = _client(app, (GATEWAY, 50000)).get("/sharpit/api/overview", headers=headers)
    assert resp.status_code == status
    if status == 403:
        assert resp.json() == {"error": MESSAGE_FORWARDED_SOURCE}


# --- spoofed X-Forwarded-For behind uvicorn's proxy-headers middleware (FORWARDED_ALLOW_IPS=*) -------------------


@pytest.mark.parametrize("peer", [LOCAL, REMOTE], ids=["local-peer", "remote-peer"])
@pytest.mark.parametrize("path", ["/sharpit/", "/sharpit/api/overview", "/sharpit/api/auth/session"])
def test_spoofed_xff_is_never_loopback(peer: tuple[str, int], path: str):
    method = "POST" if path.endswith("session") else "GET"
    spoof = {"X-Forwarded-For": "127.0.0.1"}
    closed = ProxyHeadersMiddleware(_app(False), trusted_hosts="*")
    resp = _client(closed, peer).request(method, path, headers=spoof)
    assert (resp.status_code, resp.json()) == (403, {"error": MESSAGE_FORWARDED_SOURCE})
    remote = ProxyHeadersMiddleware(_app(True), trusted_hosts="*")
    resp = _client(remote, peer).request(method, path, headers=spoof)
    assert resp.status_code == (200 if path == "/sharpit/" else 401)  # untrusted: the API needs the token


@pytest.mark.parametrize(("proxy", "spoofed"), [("127.0.0.1", "127.0.0.1"), ("10.0.0.0/8", "10.0.0.7")])
@pytest.mark.parametrize("peer", [LOCAL, REMOTE], ids=["local-peer", "remote-peer"])
def test_spoofed_xff_into_a_trusted_proxy_range_needs_the_token(proxy: str, spoofed: str, peer: tuple[str, int]):
    # --forwarded-allow-ips='*' rewrites the peer to whatever X-Forwarded-For says, here an address in the range
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, trusted_proxies=[proxy], authentication_token=TOKEN)
    spoof = {"X-Forwarded-For": spoofed}
    authed = {**spoof, "Authorization": f"Bearer {TOKEN}"}
    with _client(ProxyHeadersMiddleware(app, trusted_hosts="*"), peer) as client:
        assert client.get("/sharpit/api/overview", headers=spoof).status_code == 401
        assert client.get("/sharpit/api/overview", headers=authed).status_code == 200


# --- duplicate headers (raw ASGI: httpx would merge them) -----------------------------------------------------------


async def _raw(
    app: Any, headers: list[tuple[bytes, bytes]], path: str, method: str = "GET", peer: tuple[str, int] = LOCAL
) -> list[dict[str, Any]]:
    """The messages the app sends for one request, the start of the response first."""
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"", "headers": headers,
        "client": peer, "server": ("localhost", 80),
    }  # fmt: skip
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _raw_status(app: Any, headers: list[tuple[bytes, bytes]], path: str) -> int:
    return asyncio.run(_raw(app, headers, path))[0]["status"]


DUPLICATES = [
    [(b"host", b"localhost"), (b"host", b"localhost")],
    [(b"host", b"localhost"), (b"origin", b"http://localhost"), (b"origin", b"http://localhost")],
    [(b"host", b"localhost"), (b"sec-fetch-site", b"same-origin"), (b"sec-fetch-site", b"same-origin")],
]


@pytest.mark.parametrize("headers", DUPLICATES, ids=["host", "origin", "sec-fetch-site"])
@pytest.mark.parametrize("path", ["/sharpit", "/sharpit/", "/sharpit/api/overview"])
def test_duplicate_guard_headers_are_403(headers: list[tuple[bytes, bytes]], path: str):
    assert _raw_status(_app(False), headers[:1], path) in (200, 307)
    assert _raw_status(_app(False), headers, path) == 403


# --- inactive: every path, method and header combination is the host's 404 ----------------------------------------


INACTIVE_PATHS = sorted(
    {r[2] for r in ROWS} | {"/sharpit/api", "/sharpit/api/nope", "/sharpit/api/cli/tools/get_overview"}
)


@pytest.mark.parametrize(
    ("options", "profiles"),
    [({"enabled": "OFF"}, None), ({}, None), ({}, "prod"), ({"enabled": "OFF"}, "dev")],
    ids=["off", "default", "prod-profile", "off-beats-dev-profile"],
)
def test_inactive_is_404_everywhere(options: dict[str, str], profiles: str | None, monkeypatch: pytest.MonkeyPatch):
    if profiles:
        monkeypatch.setenv("SHARPIT_PROFILES", profiles)
    app = FastAPI()
    install(app, **options)
    expected = _client(app).get("/not-sharpit").json()

    # 1,932 requests, sent to the app itself: a client builds a request and a response object for each
    async def sweep() -> None:
        for peer in (LOCAL, REMOTE):
            for path in INACTIVE_PATHS:
                for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
                    for extra in (
                        [],
                        [(b"authorization", f"Bearer {TOKEN}".encode())],
                        [(b"x-forwarded-for", b"127.0.0.1")],
                    ):
                        headers = [(b"host", b"localhost"), *extra]
                        start, *rest = await _raw(app, headers, path, method, peer)
                        assert start["status"] == 404, (peer, method, path, headers)
                        assert b"content-security-policy" not in dict(start["headers"])
                        if method != "HEAD":
                            body = b"".join(message.get("body", b"") for message in rest)
                            assert json.loads(body) == expected == {"detail": "Not Found"}

    asyncio.run(sweep())


# --- no side effects on any GET, read from the sub-app's own route table -------------------------------------------


GET_PATHS = get_paths()


def test_get_route_table_is_complete():
    assert LANES.invalid == ()
    assert set(GET_PATHS) == {"/sharpit"} | {r[2] for r in ROWS if r[1] == "GET"} | LANE_GETS, LANES.unimportable


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"  # the sample app's source root
# spec §14: emptied by R-fastapi-security Task 3 (beans resource lines come from code objects, no source read)
SWEEP_SOURCE_READ_EXEMPT: frozenset[tuple[str, str]] = frozenset()
ALEMBIC_INI = Path(__file__).resolve().parent / "fixtures" / "alembic" / "linear" / "alembic.ini"
# spec §7.6 / §7.8: with a registered engine, a health check and an Alembic config, a GET or an MCP tool still opens
# no database connection and runs no check (the plain app has none of them, so it cannot catch that)
SWEEPS = ["plain", pytest.param("sqla", marks=pytest.mark.needs_sqlalchemy)]


def _sweep_app(variant: str, state_dir: str, **options: Any) -> tuple[FastAPI, Callable[[], list[str]]]:
    """The sample app, and a probe of what ran: health checks called and database connections checked out."""
    if variant == "plain":
        return create_app(show_banner=False, state_dir=state_dir, **options), list
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    ran: list[str] = []
    sa.event.listen(engine, "checkout", lambda *_a: ran.append("checkout"))
    app = create_app(
        show_banner=False, state_dir=state_dir, engines=[engine], alembic_config=str(ALEMBIC_INI),
        health_checks={"spy": lambda: ran.append("check") or True}, **options,
    )  # fmt: skip
    return app, lambda: ran


ADVISOR_VIOLATIONS = re.compile(r"/sharpit/api/[^/]+/rules/[^/]+/violations")
METRICS_DETAIL = "/sharpit/api/metrics/detail"
NO_SCAN_ID = {"error": "Advisor scan ID must not be blank."}  # contract: the 400 of a violations read without scanId
SIDE_EFFECTS_SENSOR = "/sharpit/api/side-effects/sensor"  # SideEffectsService.sensor: no sensor named, 400 (W6 floor)
NO_METRIC_NAME = {
    "error": "Metric name must not be blank"
}  # BootUI MetricsControllerTests.missingDetailNameIsMappedToCanonicalBadRequest


def _get_problem(path: str, resp: httpx.Response) -> str | None:
    """Why a swept GET's answer is wrong, or None."""
    if ADVISOR_VIOLATIONS.fullmatch(path):  # any advisor's violations route needs a scanId: without one, 400, no scan
        ok = resp.status_code == 400 and resp.json() == NO_SCAN_ID
    elif path == SIDE_EFFECTS_SENSOR:
        ok = resp.status_code == 400 and resp.json()["error"].startswith("Unknown Side Effects sensor 'null'")
    elif path == METRICS_DETAIL:  # BootUI requires a nonblank name; this error is returned before registry access
        ok = resp.status_code == 400 and resp.json() == NO_METRIC_NAME
    else:
        ok = resp.status_code in (200, 307, 404)
    return None if ok else f"{path}: {resp.status_code} {resp.text}"


SweepEntry = tuple[FastAPI, TestClient, Callable[[], list[str]]]
SweepFactory = Callable[[str, str, SideEffectGuard], SweepEntry]
_ACTIVE_SWEEP: SweepFactory | None = None


@pytest.fixture(scope="module")
def sweep_client(
    tmp_path_factory: pytest.TempPathFactory, _state_files: dict[str, bytes], _sweep_cwd: Path
) -> Iterator[SweepFactory]:
    """One entered sample app per (sweep kind, variant): avoids 288 app/TestClient builds and redundant cwd walks."""
    global _ACTIVE_SWEEP
    with ExitStack() as stack:
        clients: dict[tuple[str, str], tuple[FastAPI, TestClient, Callable[[], list[str]], Path]] = {}

        def get(kind: str, variant: str, guard: SideEffectGuard) -> SweepEntry:
            key = (kind, variant)
            if key not in clients:
                guard.unblock_network()
                state_dir = _seed_state_dir(tmp_path_factory, _state_files, f"sharpit-sweep-{kind}-{variant}")
                opts: dict[str, Any] = {"mcp_enabled": "ON"}
                if kind == "get":
                    opts["stream_max_seconds"] = 0.05
                app, ran = _sweep_app(variant, str(state_dir), **opts)
                client = stack.enter_context(_client(app))
                client.get("/owners")  # one host request first: the capture wiring that attaches on it is swept too
                guard.rebaseline(files=False)  # SQLAlchemy sets its logger level when its test engine is constructed
                guard.block_network()
                clients[key] = (app, client, ran, state_dir)
            app, client, ran, state_dir = clients[key]
            guard.watch_state_dir(state_dir)
            return app, client, ran

        previous = _ACTIVE_SWEEP
        _ACTIVE_SWEEP = get
        try:
            yield get
        finally:
            _ACTIVE_SWEEP = previous


@pytest.mark.usefixtures("sweep_client")
@pytest.mark.parametrize("variant", SWEEPS)
@pytest.mark.parametrize("path", GET_PATHS)
def test_every_get_no_side_effects(no_side_effects: SideEffectGuard, path: str, variant: str):
    if _ACTIVE_SWEEP is not None:
        _app, client, ran = _ACTIVE_SWEEP("get", variant, no_side_effects)
        before = len(ran())
        if ("GET", path.removeprefix("/sharpit/api")) not in SWEEP_SOURCE_READ_EXEMPT:
            no_side_effects.watch_sources(EXAMPLES)  # spec §4.4: a sharpit GET never opens the app's source
        for query in ("", "?q=sharpit&offset=0&limit=5"):
            assert _get_problem(path, client.get(path + query)) is None
        assert no_side_effects.violations == []
        assert ran()[before:] == []
        return
    state_dir = str(no_side_effects.state_dir)
    app, ran = _sweep_app(variant, state_dir, mcp_enabled="ON", stream_max_seconds=0.05)
    no_side_effects.rebaseline(files=False)  # SQLAlchemy sets its logger level when its test engine is constructed
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop connects a self-pipe socketpair once
    with _client(app) as client:
        client.get("/owners")  # one host request first: the capture wiring that attaches on it is swept too
        no_side_effects.block_network()
        if ("GET", path.removeprefix("/sharpit/api")) not in SWEEP_SOURCE_READ_EXEMPT:
            no_side_effects.watch_sources(EXAMPLES)  # spec §4.4: a sharpit GET never opens the app's source
        for query in ("", "?q=sharpit&offset=0&limit=5"):
            assert _get_problem(path, client.get(path + query)) is None
        no_side_effects.reads_done()
    assert no_side_effects.violations == []
    assert ran() == []


MCP_TOOLS = [t.name for t in TOOLS if not t.action]


def _tool_arguments(tool: str, handle: SharpitHandle) -> dict[str, Any]:
    """A tool's required arguments: built by its TOOL_ARGS (the base's or a lane's, tests/safety), or for
    get_exception_detail the id of an exception recorded here."""
    if (build := LANES.tool_args.get(tool)) is not None:
        return build(handle)
    if tool != "get_exception_detail":
        return {}
    _seed_exceptions(handle)
    store = handle.context.capture.exceptions
    assert store is not None
    return {"id": store.report()["groups"][0]["id"]}


def _assert_mcp_read_answer(
    tool: str,
    answer: dict[str, Any],
    no_side_effects: SideEffectGuard,
    ran: Callable[[], list[str]],
    before: int = 0,
) -> None:
    if tool == "get_side_effects":
        assert answer["error"]["code"] == -32602, answer
        assert answer["error"]["message"].startswith("Tool not available in this application:")
    else:
        result = answer["result"]
        assert result["isError"] is False, result
    assert no_side_effects.violations == []
    assert ran()[before:] == []


@pytest.mark.usefixtures("sweep_client")
@pytest.mark.parametrize("variant", SWEEPS)
@pytest.mark.parametrize("tool", MCP_TOOLS)
def test_every_mcp_tool_no_side_effects(no_side_effects: SideEffectGuard, tool: str, variant: str):
    if _ACTIVE_SWEEP is not None and tool not in LANES.tool_args:
        app, client, ran = _ACTIVE_SWEEP("mcp", variant, no_side_effects)
        before = len(ran())
        if ("mcp", tool) not in SWEEP_SOURCE_READ_EXEMPT:
            no_side_effects.watch_sources(EXAMPLES)  # spec §4.4: a sharpit MCP read never opens the app's source
        arguments = _tool_arguments(tool, app.state.sharpit)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        answer = client.post("/sharpit/api/mcp", json=call).json()
        _assert_mcp_read_answer(tool, answer, no_side_effects, ran, before)
        return
    app, ran = _sweep_app(variant, str(no_side_effects.state_dir), mcp_enabled="ON")
    no_side_effects.rebaseline(files=False)  # SQLAlchemy sets its logger level when its test engine is constructed
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get("/owners")
        no_side_effects.block_network()
        if ("mcp", tool) not in SWEEP_SOURCE_READ_EXEMPT:
            no_side_effects.watch_sources(EXAMPLES)  # spec §4.4: a sharpit MCP read never opens the app's source
        arguments = _tool_arguments(tool, app.state.sharpit)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        answer = client.post("/sharpit/api/mcp", json=call).json()
        no_side_effects.reads_done()
    _assert_mcp_read_answer(tool, answer, no_side_effects, ran)


CLI_LANE = """PANEL = "postgresql"
GET_ROWS = ["/sharpit/api/postgresql"]
CLI_ACTIONS = ["probe_action"]
"""


def test_cli_actions_declared_per_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 0.5.0 spec §4.4: a lane's safety file declares its CLI actions; test_cli_action_tools_gated picks them up
    package = tmp_path / "cli_lane_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "test_probe_safety.py").write_text(CLI_LANE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    cases = {tool: panel for tool, panel, _seed in cli_action_cases(safety.load("cli_lane_pkg"))}

    assert cases.get("probe_action") == "postgresql"
    assert cases.get("postgresql_read") == "postgresql"


def test_cli_action_tools_gated_is_parametrised_from_the_lanes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # review F5a-harness #2: a lane's CLI_ACTIONS reach test_cli_action_tools_gated itself, not only the helper.
    # No lane declares one yet, so this module is re-run with a planted lane and its parametrisation read back.
    package = tmp_path / "cli_wiring_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "test_probe_safety.py").write_text(CLI_LANE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    planted = safety.load("cli_wiring_pkg")
    monkeypatch.setattr(safety, "load", lambda _package="safety": planted)
    fresh: dict[str, Any] = {"__name__": "safety_matrix_replica", "__file__": __file__}

    exec(compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec"), fresh)

    marks = fresh["test_cli_action_tools_gated"].pytestmark
    cases = next(m.args[1] for m in marks if m.name == "parametrize" and m.args[0] == ("tool", "panel", "seed"))
    assert "probe_action" in [tool for tool, _panel, _seed in cases]


def test_sweep_source_read_exemptions_only_shrink() -> None:
    # spec §14: R-fastapi-security Task 3 emptied it; a new entry is a spec §14 deviation first
    assert frozenset() == SWEEP_SOURCE_READ_EXEMPT


def test_any_advisor_violations_route_may_answer_400_without_a_scan_id() -> None:
    # coordinator fix 0.5.0: every advisor panel's rule violations route needs a scanId, not only rest-api's
    resp = httpx.Response(400, json={"error": "Advisor scan ID must not be blank."})

    assert _get_problem("/sharpit/api/architecture/rules/ARCH-001/violations", resp) is None


def test_violations_400_for_another_reason_fails_the_sweep() -> None:
    resp = httpx.Response(400, json={"error": "Advisor rule ID must not be blank."})

    assert _get_problem("/sharpit/api/rest-api/rules/RAPI-MAP-001/violations", resp) is not None


def test_400_off_a_violations_route_fails_the_sweep() -> None:
    resp = httpx.Response(400, json={"error": "Advisor scan ID must not be blank."})

    assert _get_problem("/sharpit/api/architecture/rules/ARCH-001", resp) is not None


def test_metrics_detail_missing_name_accepts_only_the_contract_400() -> None:
    resp = httpx.Response(400, json={"error": "Metric name must not be blank"})

    assert _get_problem(METRICS_DETAIL, resp) is None


def test_metrics_detail_400_for_another_reason_fails_the_sweep() -> None:
    resp = httpx.Response(400, json={"error": "Metric name is invalid"})

    assert _get_problem(METRICS_DETAIL, resp) is not None


def _declared_usefixtures(fn: Any) -> list[str]:
    return [arg for mark in getattr(fn, "pytestmark", ()) if mark.name == "usefixtures" for arg in mark.args]


def test_sweeps_reuse_apps_and_entered_clients(
    request: pytest.FixtureRequest, no_side_effects: SideEffectGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost pin (TS-003): GET, MCP and read-only sweeps reuse module-scoped apps and entered TestClients."""
    entered = 0
    orig_enter = TestClient.__enter__

    def count_enter(self: TestClient) -> TestClient:
        nonlocal entered
        entered += 1
        return orig_enter(self)

    monkeypatch.setattr(TestClient, "__enter__", count_enter)
    no_side_effects.unblock_network()
    test_disabled_panel_denies_its_endpoints("vulnerabilities", "/vulnerabilities")
    disabled_entries = entered
    no_side_effects.rebaseline(files=False)
    no_side_effects.block_network()

    sweep_builds = 0
    orig_sweep = _sweep_app

    def count_sweep(*args: Any, **kwargs: Any) -> Any:
        nonlocal sweep_builds
        sweep_builds += 1
        return orig_sweep(*args, **kwargs)

    install_calls = 0
    orig_install = install

    def count_install(*args: Any, **kwargs: Any) -> Any:
        nonlocal install_calls
        install_calls += 1
        return orig_install(*args, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "_sweep_app", count_sweep)
    monkeypatch.setattr(sys.modules[__name__], "install", count_install)

    for name in _declared_usefixtures(test_every_get_no_side_effects):
        request.getfixturevalue(name)
    for path in ("/sharpit/api/overview", "/sharpit/api/panels"):
        test_every_get_no_side_effects(no_side_effects, path, "plain")
        no_side_effects.unwatch_sources()
    get_builds = sweep_builds

    for name in _declared_usefixtures(test_every_mcp_tool_no_side_effects):
        request.getfixturevalue(name)
    for tool in MCP_TOOLS[:2]:
        test_every_mcp_tool_no_side_effects(no_side_effects, tool, "plain")
        no_side_effects.unwatch_sources()
    mcp_builds = sweep_builds - get_builds

    for name in _declared_usefixtures(test_read_only_denies_panel_actions):
        request.getfixturevalue(name)
    for panel, method, path, body in ALL_WRITES[:2]:
        test_read_only_denies_panel_actions(no_side_effects, panel, method, path, body, "global")
    ro_installs = install_calls

    assert disabled_entries == 1
    assert get_builds <= 1
    assert mcp_builds <= 1
    assert ro_installs <= 1
    assert Path.cwd() != Path(__file__).resolve().parents[1]
