"""``pool-demand`` on a real install: a FastAPI app over a small pool, so the events, the pool marks, the leases and
the captured timeouts are the production ones (BootUI ``HikariPoolTimeoutCaptureTests``)."""

from __future__ import annotations

import contextlib
import pathlib
import threading
import time
import weakref
from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI, HTTPException  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.sqla import leases  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Row = dict[str, Any]


@pytest.fixture(autouse=True)
def clean_listeners(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(leases, "_marks", weakref.WeakKeyDictionary())  # no pool of an earlier test
    sqla.detach_all()
    yield
    sqla.detach_all()


@pytest.fixture
def app(tmp_path: pathlib.Path) -> Iterator[tuple[TestClient, Any]]:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}", pool_size=2, max_overflow=0, pool_timeout=0.05)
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

    @api.get("/wrapped")
    def wrapped() -> None:
        try:
            hold(3)
        except sa.exc.TimeoutError as exc:
            raise RuntimeError("no connection") from exc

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


def test_a_timeout_the_application_wraps_in_its_own_error_is_reported(app: tuple[TestClient, Any]):
    client, context = app
    assert client.get("/wrapped").status_code == 500
    _, rows = _pool_demand(context)
    assert [row["sentence"].partition(" timed out")[0].partition(": ")[2] for row in rows] == ["at least 1 checkout"]


def test_a_timeout_of_an_engine_that_is_not_registered_is_not_blamed_on_another(tmp_path: pathlib.Path):
    options: dict[str, Any] = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.05}
    idle = sa.create_engine(f"sqlite:///{tmp_path / 'idle.db'}", **options)
    other = sa.create_engine(f"sqlite:///{tmp_path / 'other.db'}", **options)
    api = FastAPI()

    @api.get("/other")
    def exhaust() -> None:
        with contextlib.closing(other.raw_connection()):
            other.raw_connection()

    handle = install(
        api, enabled="ON", show_banner=False, config_scan=False, engines=[idle],
        runtime_journal_sources=("http", "sql", "connection", "exception"),
    )  # fmt: skip
    client = TestClient(
        api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
    )  # fmt: skip
    with idle.connect():
        pass
    assert client.get("/other").status_code == 500
    check, rows = _pool_demand(handle.context)
    assert rows == []
    assert "1 pool timeout could not be matched to one data source" in check["reason"]


def test_a_pool_that_was_full_when_the_capture_began_is_not_called_free_of_waits(tmp_path: pathlib.Path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}", pool_size=2, max_overflow=0, pool_timeout=20)
    held = [engine.connect(), engine.connect()]  # their releases carry no mark: they were taken unseen
    waited: list[float] = []

    def caller() -> None:
        started = time.perf_counter()
        with engine.connect():
            waited.append(time.perf_counter() - started)

    waiter = threading.Thread(target=caller)
    waiter.start()
    handle = install(
        FastAPI(), enabled="ON", show_banner=False, config_scan=False, engines=[engine],
        runtime_journal_sources=("connection", "exception"),
    )  # fmt: skip
    waiter.join(0.2)
    for conn in held:
        conn.close()
    waiter.join(20)
    check, _ = _pool_demand(handle.context)
    assert waited[0] > 0.1
    assert "never had every connection in use" not in (check["reason"] or "")
    engine.dispose()


@pytest.mark.parametrize("pool_timeout", [None, float("inf")])
def test_a_pool_without_a_timeout_does_not_fail_the_report(tmp_path: pathlib.Path, pool_timeout: float | None):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}", pool_timeout=pool_timeout)
    api = FastAPI()

    @api.get("/a")
    def use() -> None:
        with engine.connect():
            pass

    install(
        api, enabled="ON", show_banner=False, config_scan=False, engines=[engine],
        runtime_journal_sources=("http", "connection", "exception"),
    )  # fmt: skip
    client = TestClient(
        api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
    )  # fmt: skip
    client.get("/a")
    answer = client.get("/sharpit/api/runtime-insights")
    assert answer.status_code == 200
    check = next(c for c in answer.json()["checks"] if c["kind"] == "pool-demand")
    assert "1 data source never had every connection in use" in check["reason"]


def test_pools_that_cannot_be_read_leave_their_waits_unknown(
    app: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
):
    client, _ = app

    def unreadable(_ctx: object) -> None:
        raise RuntimeError("pool")

    client.get("/hold/1")
    monkeypatch.setattr(leases, "pool_facts", unreadable)
    answer = client.get("/sharpit/api/runtime-insights")
    assert answer.status_code == 200
    check = next(c for c in answer.json()["checks"] if c["kind"] == "pool-demand")
    assert "whether a checkout waited is unknown" in check["reason"]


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
