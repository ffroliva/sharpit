"""``transaction-across-remote-call`` in a real app: a session from a dependency, and awaited calls beside it."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from fastapi import Depends, FastAPI
from sharpit import install
from sharpit.engine.collectors.insights.service import insights_service

sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("aiosqlite")
sa_async = pytest.importorskip("sqlalchemy.ext.asyncio")

pytestmark = pytest.mark.needs_sqlalchemy

KIND = "transaction-across-remote-call"
ANSWER_SECONDS = 0.03  # above the 20 ms from which a call counts


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """The report on three routes, each requested three times: ``/held`` calls out with the session as the first
    statement left it, ``/committed`` commits before, ``/parallel`` makes two calls at once."""
    app = FastAPI()
    path = tmp_path_factory.mktemp("remote") / "app.db"
    engine = sa_async.create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = sa_async.async_sessionmaker(engine)

    async def session() -> AsyncIterator[Any]:
        async with sessions() as opened:
            yield opened

    of_request = Depends(session)

    async def answer(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(ANSWER_SECONDS)
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://stock.example.test")

    @app.get("/held")
    async def held(db: Any = of_request) -> None:
        await db.execute(sa.text("select 1"))
        await client.get("/items")

    @app.get("/committed")
    async def committed(db: Any = of_request) -> None:
        await db.execute(sa.text("select 1"))
        await db.commit()
        await client.get("/items")

    @app.get("/parallel")
    async def parallel(db: Any = of_request) -> None:
        await db.execute(sa.text("select 1"))
        await asyncio.gather(client.get("/items"), client.get("/items"))

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        with TestClient(app) as browser:
            for _ in range(3):
                for route in ("/held", "/committed", "/parallel"):
                    assert browser.get(route).status_code == 200
            assert browser.portal is not None
            browser.portal.call(engine.dispose)
            service = insights_service(handle.context)
            found = service.report()
            rows = {str(row["subject"]): row for row in found["observations"] if row["kind"] == KIND}
            yield {
                "check": next(check for check in found["checks"] if check["kind"] == KIND),
                "rows": rows,
                "cells": {
                    subject: [cells["cells"] for cells in service.insight(str(row["id"]))["rows"]]
                    for subject, row in rows.items()
                },
            }
    finally:
        handle.uninstall_capture()


def test_a_session_from_a_dependency_keeps_its_transaction_and_connection_during_an_awaited_call(report: Any) -> None:
    row = report["rows"].get("GET /held", {})
    assert row.get("status") == "OBSERVED"
    assert row["affected"] == 3
    assert "kept its transaction open across a call to `GET stock.example.test/items` in 3 of 3" in row["sentence"]
    assert "its connection was held a median" in row["sentence"]


def test_the_advice_says_when_sqlalchemy_ends_a_transaction_and_to_commit_before_the_call(report: Any) -> None:
    advice = " ".join(report["rows"].get("GET /held", {"whatToCheck": []})["whatToCheck"])
    assert "SQLAlchemy begins a transaction at the first statement" in advice
    assert "a session from a dependency" in advice
    assert "`session.commit()` before the remote call" in advice
    assert "`expire_on_commit`" in advice


def test_a_commit_before_the_call_is_no_finding(report: Any) -> None:
    assert report["check"]["eligibleRequests"] == 9
    assert "GET /committed" not in report["rows"]


def test_two_parallel_calls_count_their_union_and_not_their_sum(report: Any) -> None:
    sentence = report["rows"]["GET /parallel"]["sentence"]
    together = re.search(r"Together the calls of one transaction took a median ([\d.]+) ms of it", sentence)
    assert together is not None
    times: dict[str, float] = {}
    for request, _call, milliseconds, *_rest in report["cells"]["GET /parallel"]:
        times[request] = times.get(request, 0) + float(milliseconds)
    assert float(together[1]) < max(times.values())
