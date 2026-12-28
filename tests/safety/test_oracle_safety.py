"""The ``oracle`` panel's safety rows: the read is a POST or a CLI action, and the report has no side effect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install

try:  # no module-level skip: the shared safety matrix imports this file
    from tests.engine.collectors.oracle import test_oracle_service as fake
except pytest.skip.Exception:  # SQLAlchemy is not installed
    fake = None

PANEL = "oracle"
GET_ROWS = ["/sharpit/api/oracle"]
WRITE_ROWS = [("POST", "/sharpit/api/oracle/read")]
CLI_ACTIONS = ["oracle_read"]


@pytest.mark.needs_sqlalchemy
def test_the_report_has_no_side_effect_over_http_mcp_and_cli(no_side_effects: SideEffectGuard) -> None:
    no_side_effects.unblock_network()  # each event loop connects a self-pipe socketpair on Windows
    server = fake._server()
    _ctx, engine = fake._one(server)
    server.connections.clear()
    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        mcp_enabled="ON",
        state_dir=str(no_side_effects.state_dir),
        engines=[engine],
    )
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_oracle_report"}}
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        no_side_effects.block_network()
        report = client.get("/sharpit/api/oracle")
        tool = client.post("/sharpit/api/mcp", json=call)
        command = client.post("/sharpit/api/cli/tools/get_oracle_report", json={})
    assert report.status_code == 200
    assert report.json()["status"] == "NOT_READ"
    assert command.json() == report.json()
    assert tool.json()["result"]["isError"] is False
    assert (server.log, server.connections) == ([], [])
    assert no_side_effects.violations == []
