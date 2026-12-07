"""Integration tests for ``errors-behind-2xx`` with the real ``transaction`` producer."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy
KIND = "errors-behind-2xx"


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _setup_app(tmp_path: Path) -> tuple[Any, Any, Any]:
    db_path = tmp_path / "app.db"
    engine = sa.create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(sa.text("create table orders (id integer)"))

    app = FastAPI()

    @app.post("/rollback-root")
    def rollback_root() -> dict[str, bool]:
        with engine.connect() as conn:
            tx = conn.begin()
            conn.execute(sa.text("insert into orders (id) values (1)"))
            tx.rollback()
        return {"ok": True}

    @app.post("/rollback-savepoint")
    def rollback_savepoint() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
            sp = conn.begin_nested()
            conn.execute(sa.text("insert into orders (id) values (2)"))
            sp.rollback()
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    return handle, engine, client


def test_a_rolled_back_root_transaction_behind_a_2xx_is_reported_with_the_real_producer(tmp_path: Path) -> None:
    handle, engine, client = _setup_app(tmp_path)
    try:
        assert client.post("/rollback-root").status_code == 200
        service = insights_service(handle.context)
        report = service.report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 1

        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        observation = observations[0]
        assert observation["status"] == "OBSERVED"
        assert observation["subject"] == "POST /rollback-root"
        assert "1 request whose transaction rolled back" in observation["sentence"]

        detail = service.insight(str(observation["id"]))
        assert detail["rows"][0]["cells"][1] == "200"
        assert str(detail["rows"][0]["cells"][2]).startswith("rolled-back transaction: ")
    finally:
        handle.uninstall_capture()
        engine.dispose()


# ported: ErrorsBehind2xx.java:203-208
def test_a_rolled_back_savepoint_is_not_evidence(tmp_path: Path) -> None:
    handle, engine, client = _setup_app(tmp_path)
    try:
        assert client.post("/rollback-savepoint").status_code == 200
        tx_records = handle.context.capture.journal.records("transaction")
        assert len(tx_records) == 2
        assert any(r["savepoint"] is True and r["nested"] is True and r["rolledBack"] is True for r in tx_records)
        assert any(r["savepoint"] is False and r["nested"] is False and r["rolledBack"] is False for r in tx_records)

        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 0
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        handle.uninstall_capture()
        engine.dispose()
