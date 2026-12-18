"""The credentials of an engine URL never reach the surfaces that describe the engine.

Health, the connection pool report and the SQL trace report name each engine by its URL with the user and password
removed. These tests pin that for their HTTP and MCP forms, for a password in the URL's userinfo and for one in its
query string, under the default exposure and masking settings. A secret that is absent from the output proves nothing
unless it was present in the input and the surface did describe the engine, so the engines are checked for the secrets
and each case for both database names.

The app has connected to nothing: what a failed health check or a traced statement reports is not covered here.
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

DATABASES = ("userinfo_db", "querystring_db")
URLS = (
    f"postgresql+psycopg://{USER}:{PASSWORD}@localhost:5432/{DATABASES[0]}",
    f"postgresql+psycopg://localhost:5432/{DATABASES[1]}?user={QS_USER}&password={QS_PASSWORD}",
)

HTTP_SURFACES = (
    "/sharpit/api/health",
    "/sharpit/api/database-connection-pools/pools",
    "/sharpit/api/sql-trace",
)

MCP_TOOLS = (
    "get_health",
    "get_database_connection_pools",
    "get_sql_traces",
)


@pytest.fixture  # per test: the SQL trace hook does not outlive the test that installed it
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # These variables override install(), and FULL shows the user name by design.
    monkeypatch.delenv("SHARPIT_EXPOSE_VALUES", raising=False)
    monkeypatch.delenv("SHARPIT_MASK_SECRETS", raising=False)
    engines = [sa.create_engine(url) for url in URLS]
    # Positive control: the secrets are in the engines, so their absence below is evidence.
    rendered = " ".join(e.url.render_as_string(hide_password=False) for e in engines)
    assert [s for s in SECRETS if s not in rendered] == []
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, mcp_enabled="ON", engines=engines)
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)


def _mcp(client: TestClient, tool: str) -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post("/sharpit/api/mcp", json=call)


def _assert_describes_both_engines_without_credentials(text: str) -> None:
    assert [d for d in DATABASES if d not in text] == []
    assert [s for s in SECRETS if s in text] == []


@pytest.mark.parametrize("path", HTTP_SURFACES)
def test_http_surface_carries_no_engine_credentials(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    _assert_describes_both_engines_without_credentials(resp.text)


@pytest.mark.parametrize("tool", MCP_TOOLS)
def test_mcp_tool_carries_no_engine_credentials(client: TestClient, tool: str) -> None:
    resp = _mcp(client, tool)
    assert resp.status_code == 200
    assert resp.json()["result"]["isError"] is False
    _assert_describes_both_engines_without_credentials(resp.text)
