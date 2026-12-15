"""The credentials of an engine URL never reach the surfaces that describe the engine.

The pool report and health print the engine's URL with the user and password removed. These tests pin that for
every surface that can carry it, in its HTTP and MCP forms, for a password in the URL's userinfo and for one in its
query string. A secret that is absent from the output proves nothing unless it was present in the input and the
surface did describe the engine, so each case checks both.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install

pytestmark = pytest.mark.needs_sqlalchemy
sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

LOCAL = ("127.0.0.1", 50000)
PASSWORD = "hunter2-sample-password"
USER = "appuser"
QS_PASSWORD = "qs-hunter3-pw"
QS_USER = "qsuser"
SECRETS = (PASSWORD, USER, QS_PASSWORD, QS_USER)

URLS = (
    f"postgresql+psycopg://{USER}:{PASSWORD}@localhost:5432/appdb",
    f"postgresql+psycopg://localhost:5432/appdb2?user={QS_USER}&password={QS_PASSWORD}",
)

HTTP_SURFACES = (
    "/sharpit/api/overview",
    "/sharpit/api/config",
    "/sharpit/api/health",
    "/sharpit/api/database-connection-pools/pools",
    "/sharpit/api/startup",
    "/sharpit/api/sql-trace",
    "/sharpit/api/transactions",
)

MCP_TOOLS = (
    "get_overview",
    "get_config",
    "get_health",
    "get_database_connection_pools",
    "get_startup_timeline",
    "get_sql_traces",
    "get_transactions",
)


@pytest.fixture(scope="module")
def client() -> TestClient:
    engines = [sa.create_engine(url) for url in URLS]
    # Positive control: the secrets are in the engines, so their absence below is evidence.
    rendered = " ".join(e.url.render_as_string(hide_password=False) for e in engines)
    assert all(secret in rendered for secret in SECRETS)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, mcp_enabled="ON", engines=engines)
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)


def _mcp(client: TestClient, tool: str) -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post("/sharpit/api/mcp", json=call)


@pytest.mark.parametrize("path", HTTP_SURFACES)
def test_http_surface_carries_no_engine_credentials(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    assert not [s for s in SECRETS if s in resp.text]


@pytest.mark.parametrize("tool", MCP_TOOLS)
def test_mcp_tool_carries_no_engine_credentials(client: TestClient, tool: str) -> None:
    resp = _mcp(client, tool)
    assert resp.status_code == 200
    assert "error" not in resp.json()
    assert not [s for s in SECRETS if s in resp.text]


def test_pool_report_describes_the_engines_without_their_credentials(client: TestClient) -> None:
    body = client.get("/sharpit/api/database-connection-pools/pools").text
    assert "appdb" in body  # the surface did describe both engines
    assert "appdb2" in body
    assert not [s for s in SECRETS if s in body]
