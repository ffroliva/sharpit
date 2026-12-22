"""``pool-demand`` on a real install: a FastAPI app over a small pool, so the events, the pool marks, the leases and
the captured timeouts are the production ones (BootUI ``HikariPoolTimeoutCaptureTests``)."""

from __future__ import annotations

import pathlib
from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI, HTTPException  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Row = dict[str, Any]


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


@pytest.fixture
def app(tmp_path: pathlib.Path) -> Iterator[tuple[TestClient, Any]]:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}", pool_size=1, max_overflow=1, pool_timeout=0.05)
    api = FastAPI()

    def hold(connections: int) -> None:
        held = [engine.connect() for _ in range(min(connections, 2))]
        try:
            if connections > 2:
                engine.connect()  # every slot is taken by this request: the pool times out
        finally:
            for conn in held:
                conn.close()

    @api.get("/hold/{connections}")
    def take(connections: int) -> dict[str, int]:
        hold(connections)
        return {"held": connections}

    @api.get("/handled")
    def handled() -> None:
        try:
            hold(3)
        except sa.exc.TimeoutError as exc:
            raise HTTPException(503) from exc

    handle = install(
        api, enabled="ON", show_banner=False, config_scan=False, engines=[engine],
        runtime_journal_sources=("http", "sql", "connection", "exception"),
    )  # fmt: skip
    client = TestClient(
        api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
    )  # fmt: skip
    yield client, handle.context
    engine.dispose()


def _pool_demand(context: Any) -> tuple[Row, list[Row]]:
    report = insights_service(context).report()
    check = next(c for c in report["checks"] if c["kind"] == "pool-demand")
    return check, [o for o in report["observations"] if o["kind"] == "pool-demand"]


def test_a_timeout_that_leaves_the_handler_is_reported_with_its_route(app: tuple[TestClient, Any]):
    client, context = app
    assert client.get("/hold/3").status_code == 500
    check, rows = _pool_demand(context)
    assert (check["status"], len(rows)) == ("EVALUATED", 1)
    assert (
        "at least 1 checkout timed out, with the pool limited to 2 connections and a pool timeout of 50 ms"
        in (rows[0]["sentence"])
    )
    cells = insights_service(context).insight(rows[0]["id"])["rows"][0]["cells"]
    assert cells[:3] == ["GET /hold/{connections}", "3", "1"]


def test_a_handled_timeout_leaves_the_answer_unknown_not_clean(app: tuple[TestClient, Any]):
    client, context = app
    assert client.get("/handled").status_code == 503
    check, rows = _pool_demand(context)
    assert (check["status"], rows) == ("INSUFFICIENT", [])
    assert "whether a checkout waited is unknown" in check["reason"]


def test_a_pool_that_always_had_a_free_connection_is_reported_as_free_of_waits(app: tuple[TestClient, Any]):
    client, context = app
    assert [client.get("/hold/1").status_code for _ in range(3)] == [200] * 3
    check, rows = _pool_demand(context)
    assert (check["status"], check["eligibleRequests"], rows) == ("EVALUATED", 3, [])
    assert "never had every connection in use" in check["reason"]


def test_reading_the_report_takes_no_connection(app: tuple[TestClient, Any]):
    client, context = app
    client.get("/hold/2")
    before = len(context.capture.journal.records("connection"))
    pool = context.engines[0].pool
    counters = (pool.checkedin(), pool.checkedout())
    _pool_demand(context)
    assert before == 2
    assert (pool.checkedin(), pool.checkedout()) == counters
    assert len(context.capture.journal.records("connection")) == before
