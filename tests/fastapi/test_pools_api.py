"""Connection pool endpoints (F7, spec §7.7, §13.2): the report, one pool's snapshot by name, the sizing report, and the
MCP and CLI tools."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.tools import TOOLS
from sharpit.fastapi.adapter import SharpitHandle

pytestmark = pytest.mark.needs_sqlalchemy
sa = pytest.importorskip("sqlalchemy")

LOCAL = ("127.0.0.1", 50000)
POOLS = "/sharpit/api/database-connection-pools/pools"
SIZING = "/sharpit/api/database-connection-pools/sizing"
SIZING_TOOL = "get_database_connection_pool_sizing"


@pytest.fixture(autouse=True)
def clean_listeners(no_earlier_pools: None) -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _install(*engines: Any, **options: Any) -> tuple[TestClient, SharpitHandle]:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, mcp_enabled="ON", engines=list(engines), **options)
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False), handle


def _client(*engines: Any, **options: Any) -> TestClient:
    return _install(*engines, **options)[0]


def _queue_pool(folder: Path, name: str = "app") -> Any:
    return sa.create_engine(f"sqlite:///{folder / name}.db", poolclass=sa.QueuePool)


def _mcp(client: TestClient, tool: str) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post("/sharpit/api/mcp", json=call).json().get("result", {}).get("structuredContent", {})


def _cli(client: TestClient, tool: str) -> dict[str, Any]:
    return client.post(f"/sharpit/api/cli/tools/{tool}", json={}).json()


def test_pools_and_snapshot_by_name(tmp_path: Path):
    client = _client(sa.create_engine(f"sqlite:///{tmp_path / 'app.db'}", poolclass=sa.QueuePool))
    (pool,) = client.get(POOLS).json()["pools"]
    assert "/" in pool["poolName"]  # sqlite+pysqlite:///...: the snapshot route takes a path-shaped name
    resp = client.get(f"{POOLS}/{quote(pool['poolName'], safe='')}/snapshot")
    assert resp.status_code == 200
    assert tuple(resp.json()) == ("timestamp", "active", "idle", "total", "pending")


def test_snapshot_unknown_404(tmp_path: Path):
    client = _client(sa.create_engine(f"sqlite:///{tmp_path / 'app.db'}", poolclass=sa.NullPool))
    assert client.get(f"{POOLS}/nope/snapshot").status_code == 404
    (pool,) = client.get(POOLS).json()["pools"]
    assert client.get(f"{POOLS}/{quote(pool['poolName'], safe='')}/snapshot").status_code == 404  # no statistics


def test_get_database_connection_pools_mcp(tmp_path: Path):
    client = _client(sa.create_engine(f"sqlite:///{tmp_path / 'app.db'}", poolclass=sa.QueuePool))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_database_connection_pools"}}
    result = client.post("/sharpit/api/mcp", json={**call, "params": {**call["params"], "arguments": {}}}).json()
    content = result["result"]["structuredContent"]
    assert "poolLibraryPresent" in content
    assert content["poolLibraryPresent"] is True
    assert content["total"] == 1


# ported: DatabaseConnectionPoolsControllerTests.sizingDelegatesToEngineSizingReport
def test_sizing_answers_the_report_of_the_insights_service(tmp_path: Path):
    client, handle = _install(_queue_pool(tmp_path))
    response = client.get(SIZING)
    assert response.status_code == 200
    report = response.json()
    assert report["poolLibraryPresent"] is True
    assert report["framework"] == "fastapi"
    assert report["runtimeInsightsAvailable"] is True
    assert report["total"] == 1
    assert report == insights_service(handle.context).pool_sizing()


def test_sizing_without_a_pool_library_says_so(monkeypatch: pytest.MonkeyPatch):
    client = _client()
    monkeypatch.setattr(sqla, "sqlalchemy_module", lambda: None)
    response = client.get(SIZING)
    assert response.status_code == 200
    report = response.json()
    assert report["poolLibraryPresent"] is False
    assert report["total"] == 0
    assert report["pools"] == []


# ported: AbstractMcpConformanceTest.testMcpPoolSizingMatchesRestContractWhenConnectionPoolsAreAvailable
@pytest.mark.parametrize("ask", [_mcp, _cli], ids=["mcp", "cli"])
def test_the_sizing_tool_answers_what_the_route_answers(tmp_path: Path, ask: Any):
    client = _client(_queue_pool(tmp_path), _queue_pool(tmp_path, "other"))
    answer = ask(client, SIZING_TOOL)
    assert answer.get("total") == 2
    assert answer == client.get(SIZING).json()


def test_with_the_sql_trace_panel_off_every_pool_is_listed_and_undecided(tmp_path: Path):
    engines = (_queue_pool(tmp_path), _queue_pool(tmp_path, "other"))
    response = _client(*engines, panels={"sql-trace": {"enabled": False}}).get(SIZING)
    assert response.status_code == 200
    assert [pool["status"] for pool in response.json()["pools"]] == ["INSUFFICIENT_EVIDENCE"] * 2


@pytest.mark.parametrize("ask", [_mcp, _cli], ids=["mcp", "cli"])
def test_the_sizing_tool_names_the_captures_low_footprint_mode_paused(tmp_path: Path, ask: Any):
    client, handle = _install(_queue_pool(tmp_path))
    handle.context.peek("low-footprint").suspend()  # not the action, which also collects the whole heap
    answer = ask(client, SIZING_TOOL)
    notice = answer.get("lowFootprint", {})
    assert notice.get("components") == ["runtime-journal", "sqla-listeners"]
    assert notice["paused"] is True
    assert "disable_low_footprint" in notice["hint"]
    listed = {component["id"] for component in _cli(client, "get_low_footprint")["components"]}
    assert set(notice["components"]) <= listed
    assert answer["pools"][0]["headline"].endswith("(capture paused).")
    _cli(client, "disable_low_footprint")
    assert "lowFootprint" not in ask(client, SIZING_TOOL)


def test_the_loop_serves_other_requests_while_a_sizing_report_is_built(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False)
    served, served_meanwhile = threading.Event(), []

    @app.get("/other")
    async def other() -> None:
        served.set()

    async def read() -> list[int]:
        loop, building = asyncio.get_running_loop(), asyncio.Event()

        def build() -> dict[str, Any]:
            loop.call_soon_threadsafe(building.set)
            served_meanwhile.append(served.wait(5))  # the bound is reached only when the build holds the loop
            return {}

        monkeypatch.setattr(insights_service(handle.context), "pool_sizing", build)
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            report = asyncio.create_task(client.get(SIZING))
            await building.wait()
            return [(await client.get("/other")).status_code, (await report).status_code]

    assert asyncio.run(read()) == [200, 200]
    assert served_meanwhile == [True]


def test_the_tool_and_the_playbook_say_where_more_traffic_does_not_help():
    playbook = "skills/sharpit/references/playbooks/database-efficiency.md"
    texts = [
        (Path(__file__).parents[2] / root / playbook).read_text(encoding="utf-8") for root in ("", "plugins/sharpit")
    ]
    texts.append(next(tool.description for tool in TOOLS if tool.name == SIZING_TOOL))
    assert ["METADATA_ONLY exposure" in text for text in texts] == [True] * 3
