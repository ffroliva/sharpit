"""Reading the pool sizing report has no side effects (AGENTS.md safety model 4)."""

from __future__ import annotations

import pytest

try:  # no module-level skip: the shared safety matrix imports this file
    import sqlalchemy as sa
except ImportError:
    sa = None

from examples.fastapi_sample.app import create_app
from fastapi.testclient import TestClient

from conftest import SideEffectGuard

SIZING = "/sharpit/api/database-connection-pools/sizing"


@pytest.mark.needs_sqlalchemy
def test_the_sizing_route_and_tool_have_no_side_effects(no_side_effects: SideEffectGuard):
    engine = sa.create_engine("sqlite://", poolclass=sa.QueuePool)
    connects: list[object] = []
    app = create_app(show_banner=False, state_dir=str(no_side_effects.state_dir), mcp_enabled="ON", engines=[engine])
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop connects a self-pipe socketpair once
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        sa.event.listen(engine, "do_connect", lambda *args: connects.append(args))
        no_side_effects.block_network()
        response = client.get(SIZING)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        tool = client.post("/sharpit/api/mcp", json={**call, "params": {"name": "get_database_connection_pool_sizing"}})
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert tool.json()["result"]["isError"] is False
    assert connects == []
    assert no_side_effects.violations == []
