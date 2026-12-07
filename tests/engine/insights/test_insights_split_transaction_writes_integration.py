"""Real-install integration tests for ``split-transaction-writes`` over FastAPI and SQLAlchemy."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from fastapi import Depends, FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.transactions import TransactionRecorder  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy
KIND = "split-transaction-writes"


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _make_engine(tmp_path: Path, *, isolation_level: str | None = None) -> Any:
    db_path = tmp_path / "app.db"
    kwargs: dict[str, Any] = {
        "poolclass": sa.pool.QueuePool,
        "connect_args": {"check_same_thread": False},
    }
    if isolation_level is not None:
        kwargs["isolation_level"] = isolation_level
    engine = sa.create_engine(f"sqlite:///{db_path}", **kwargs)
    with engine.begin() as conn:
        conn.execute(sa.text("create table orders (id integer)"))
    return engine


def _setup_app(tmp_path: Path, *, isolation_level: str | None = None) -> tuple[Any, Any, Any, list[Any]]:
    engine = _make_engine(tmp_path, isolation_level=isolation_level)
    held_connections: list[Any] = []
    app = FastAPI()

    @app.post("/split")
    def split_writes() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (2)"))
        return {"ok": True}

    @app.post("/single")
    def single_tx() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
            conn.execute(sa.text("insert into orders (id) values (2)"))
        return {"ok": True}

    @app.post("/held-after-commit")
    def held_after_commit() -> dict[str, bool]:
        conn = engine.connect()
        held_connections.append(conn)
        with conn.begin():
            conn.execute(sa.text("insert into orders (id) values (1)"))
            conn.execute(sa.text("insert into orders (id) values (2)"))
        return {"ok": True}

    @app.post("/autocommit")
    def autocommit_writes() -> dict[str, bool]:
        with engine.connect() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
            conn.execute(sa.text("insert into orders (id) values (2)"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    return handle, engine, client, held_connections


def _teardown(handle: Any, engine: Any, held_connections: list[Any]) -> None:
    for conn in held_connections:
        conn.close()
    handle.uninstall_capture()
    engine.dispose()


def test_two_writes_in_separate_transactions_are_reported_as_split(tmp_path: Path) -> None:
    handle, engine, client, held = _setup_app(tmp_path)
    try:
        assert client.post("/split").status_code == 200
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
        assert observation["subject"] == "POST /split"
        assert (
            "recorded writes in 2 groups across data sources or recorded transaction boundaries"
            in (observation["sentence"])
        )

        detail = service.insight(str(observation["id"]))
        boundaries = str(detail["rows"][0]["cells"][2])
        assert "recorded physical boundary 1 (no rollback reported)" in boundaries
        assert "recorded physical boundary 2 (no rollback reported)" in boundaries
    finally:
        _teardown(handle, engine, held)


def test_two_writes_in_one_transaction_are_not_reported(tmp_path: Path) -> None:
    handle, engine, client, held = _setup_app(tmp_path)
    try:
        assert client.post("/single").status_code == 200
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 0
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        _teardown(handle, engine, held)


def test_a_held_connection_after_commit_keeps_the_window_complete(tmp_path: Path) -> None:
    handle, engine, client, held = _setup_app(tmp_path)
    try:
        assert client.post("/held-after-commit").status_code == 200
        assert len(held) == 1
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, TransactionRecorder)
        assert len(recorder._unsettled) == 1  # connection stays checked out, so pool checkin has not settled

        journal = handle.context.capture.journal
        assert journal is not None
        tx_records = journal.records("transaction")
        assert len(tx_records) == 1
        assert tx_records[0]["boundaryKnown"] is True
        assert int(tx_records[0]["durationNanos"]) >= 0

        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 0
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        _teardown(handle, engine, held)


def test_panel_paused_still_feeds_the_insight(tmp_path: Path) -> None:
    handle, engine, client, held = _setup_app(tmp_path)
    try:
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, TransactionRecorder)
        recorder.set_recording(False)

        assert client.post("/split").status_code == 200
        panel_report = recorder.report([])
        assert panel_report["capturing"] is False
        assert panel_report["totalCaptured"] == 0
        assert panel_report["entries"] == []

        journal = handle.context.capture.journal
        assert journal is not None
        assert len(journal.records("transaction")) == 2

        service = insights_service(handle.context)
        report = service.report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 1
        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        assert observations[0]["subject"] == "POST /split"
        detail = service.insight(str(observations[0]["id"]))
        assert "recorded physical boundary 1 (no rollback reported)" in str(detail["rows"][0]["cells"][2])
    finally:
        _teardown(handle, engine, held)


def test_autocommit_engine_is_not_reported_as_split_by_recorded_boundaries(tmp_path: Path) -> None:
    handle, engine, client, held = _setup_app(tmp_path, isolation_level="AUTOCOMMIT")
    try:
        assert client.post("/autocommit").status_code == 200
        journal = handle.context.capture.journal
        assert journal is not None
        assert journal.records("transaction") == ()

        service = insights_service(handle.context)
        report = service.report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 1

        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        detail = service.insight(str(observations[0]["id"]))
        boundaries = str(detail["rows"][0]["cells"][2])
        assert "recorded physical boundary" not in boundaries
        assert "outside recorded transactions (autocommit candidate)" in boundaries
    finally:
        _teardown(handle, engine, held)


def test_one_transaction_across_loop_and_worker_threads_produces_no_split_finding(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table audit (id integer)"))
    app = FastAPI()

    def get_db() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
            db.execute(sa.text("insert into audit (id) values (1)"))
            db.commit()
        finally:
            db.close()

    @app.post("/cross-thread")
    async def cross_thread(db: Session = Depends(get_db)) -> dict[str, bool]:  # noqa: B008
        db.execute(sa.text("insert into orders (id) values (1)"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/cross-thread").status_code == 200
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["findings"] == 0
        assert check["eligibleRequests"] == 1
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_async_endpoint_with_sync_dependency_and_post_commit_read_produces_no_false_split(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table users (id integer)"))
        conn.execute(sa.text("insert into users (id) values (1)"))
    app = FastAPI()

    def get_db() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    def get_user(db: Session = Depends(get_db)) -> int:  # noqa: B008
        return int(db.execute(sa.text("select id from users")).scalar_one())

    @app.post("/async-refresh")
    async def async_refresh(_user: int = Depends(get_user), db: Session = Depends(get_db)) -> dict[str, int]:  # noqa: B008
        db.execute(sa.text("insert into orders (id) values (1)"))
        db.execute(sa.text("insert into orders (id) values (2)"))
        db.commit()
        n = int(db.execute(sa.text("select count(*) from orders")).scalar_one())
        return {"n": n}

    @app.post("/sync-refresh")
    def sync_refresh(_user: int = Depends(get_user), db: Session = Depends(get_db)) -> dict[str, int]:  # noqa: B008
        db.execute(sa.text("insert into orders (id) values (1)"))
        db.execute(sa.text("insert into orders (id) values (2)"))
        db.commit()
        n = int(db.execute(sa.text("select count(*) from orders")).scalar_one())
        return {"n": n}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/async-refresh").status_code == 200
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["findings"] == 0
        assert check["eligibleRequests"] == 1
        assert [o for o in report["observations"] if o["kind"] == KIND] == []

        assert client.post("/sync-refresh").status_code == 200
        report_after_sync = insights_service(handle.context).report()
        check_after_sync = next(c for c in report_after_sync["checks"] if c["kind"] == KIND)
        assert check_after_sync["status"] == "EVALUATED"
        assert check_after_sync["eligibleRequests"] == 2
        assert check_after_sync["findings"] == 0
        assert [o for o in report_after_sync["observations"] if o["kind"] == KIND] == []
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_sync_endpoint_with_sync_dependency_reports_real_split(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table users (id integer)"))
        conn.execute(sa.text("create table audit (id integer)"))
        conn.execute(sa.text("insert into users (id) values (1)"))
    app = FastAPI()

    def get_db() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    def get_user(db: Session = Depends(get_db)) -> int:  # noqa: B008
        return int(db.execute(sa.text("select id from users")).scalar_one())

    @app.post("/sync")
    def sync_split(_user: int = Depends(get_user), db: Session = Depends(get_db)) -> dict[str, bool]:  # noqa: B008
        db.execute(sa.text("insert into orders (id) values (1)"))
        db.commit()
        db.execute(sa.text("insert into audit (id) values (1)"))
        db.commit()
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/sync").status_code == 200
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 1
        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        assert observations[0]["status"] == "OBSERVED"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_panel_clear_mid_transaction_offers_on_commit_without_drop_or_false_finding(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table audit (id integer)"))
    app = FastAPI()
    holder: dict[str, Any] = {}

    @app.post("/clear-mid-tx")
    def clear_mid_tx() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
            holder["handle"].context.capture.transactions.clear()
            conn.execute(sa.text("insert into audit (id) values (1)"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    holder["handle"] = handle
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/clear-mid-tx").status_code == 200
        journal = handle.context.capture.journal
        assert journal is not None
        assert len(journal.records("transaction")) == 1
        assert journal.status()["dropped"] == {}

        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 0
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_panel_clear_during_open_transaction_keeps_prior_and_later_splits_evaluated(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table audit (id integer)"))
    app = FastAPI()
    holder: dict[str, Any] = {}

    @app.post("/clear")
    def clear() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("select 1"))
            holder["handle"].context.capture.transactions.clear()
        return {"ok": True}

    @app.post("/split")
    def split() -> dict[str, bool]:
        with engine.begin() as conn:
            conn.execute(sa.text("insert into orders (id) values (1)"))
        with engine.begin() as conn:
            conn.execute(sa.text("insert into audit (id) values (1)"))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    holder["handle"] = handle
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/split").status_code == 200
        assert client.post("/clear").status_code == 200
        for _ in range(5):
            assert client.post("/split").status_code == 200
        handle.context.capture.transactions.clear()

        journal = handle.context.capture.journal
        assert journal is not None
        assert journal.status()["dropped"] == {}
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 6
        assert check["findings"] == 1
        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        assert observations[0]["status"] == "OBSERVED"
        assert observations[0]["affected"] == 6
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_evicted_open_transaction_marks_request_unplaced_without_false_split(tmp_path: Path) -> None:
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'evict.db'}",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.NullPool,
    )
    with engine.begin() as conn:
        conn.execute(sa.text("create table orders (id integer)"))
        conn.execute(sa.text("create table audit (id integer)"))
    app = FastAPI()
    held: list[tuple[Any, Any]] = []

    @app.post("/hold")
    def hold() -> dict[str, bool]:
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(sa.text("insert into orders (id) values (1)"))
        conn.execute(sa.text("insert into audit (id) values (1)"))
        held.append((conn, tx))
        return {"ok": True}

    @app.post("/open")
    def open_tx() -> dict[str, bool]:
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(sa.text("select 1"))
        held.append((conn, tx))
        return {"ok": True}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        transactions_max_entries=2,
    )
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/hold").status_code == 200
        for _ in range(4):
            assert client.post("/open").status_code == 200
        for conn, tx in held:
            tx.commit()
            conn.close()
        held.clear()

        journal = handle.context.capture.journal
        assert journal is not None
        assert journal.status()["dropped"] == {"transaction": 1}

        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "INSUFFICIENT"
        assert check["eligibleRequests"] == 0
        assert check["findings"] == 0
        assert "dropped 1 events" in str(check["reason"])
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        for conn, tx in held:
            tx.close()
            conn.close()
        handle.uninstall_capture()
        engine.dispose()


@pytest.mark.xfail(strict=True, reason="timeline outcome unknown")
def test_an_evicted_open_transaction_reads_outcome_unknown_in_the_profile_touched_list_and_timeline(
    tmp_path: Path,
) -> None:
    from sharpit.engine.capture.request_journal.profiles import request_journal_profile

    engine = _make_engine(tmp_path)
    app = FastAPI()
    held: list[tuple[Any, Any]] = []

    @app.post("/hold")
    def hold() -> dict[str, bool]:
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(sa.text("insert into orders (id) values (1)"))
        held.append((conn, tx))
        return {"ok": True}

    @app.post("/open")
    def open_tx() -> dict[str, bool]:
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(sa.text("select 1"))
        held.append((conn, tx))
        return {"ok": True}

    handle = install(
        app, enabled="ON", show_banner=False, config_scan=False, engines=[engine], transactions_max_entries=2
    )
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/hold").status_code == 200
        for _ in range(4):  # the bound is twice the panel limit: the first open row is evicted
            assert client.post("/open").status_code == 200
        journal = handle.context.capture.journal
        assert journal is not None
        first = journal.records("http")[0]["requestId"]
        profile = request_journal_profile(handle.context, first)
        touched = profile["touched"]["transactions"]
        assert len(touched) == 1
        assert touched[0].endswith(" (outcome unknown)")
        items = [item for item in profile["timeline"] if item["source"] == "transaction"]
        assert [item["detail"].split(" · ")[0] for item in items] == ["outcome unknown"]
        assert [item["severity"] for item in items] == ["WARN"]
    finally:
        for conn, tx in held:
            tx.close()
            conn.close()
        handle.uninstall_capture()
        engine.dispose()


def test_async_endpoint_with_sync_dependency_reports_real_split(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table users (id integer)"))
        conn.execute(sa.text("create table audit (id integer)"))
        conn.execute(sa.text("insert into users (id) values (1)"))
    app = FastAPI()

    def get_db() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    def get_user(db: Session = Depends(get_db)) -> int:  # noqa: B008
        return int(db.execute(sa.text("select id from users")).scalar_one())

    @app.post("/async-split")
    async def async_split(_user: int = Depends(get_user), db: Session = Depends(get_db)) -> dict[str, bool]:  # noqa: B008
        db.execute(sa.text("insert into orders (id) values (1)"))
        db.commit()
        db.execute(sa.text("insert into audit (id) values (1)"))
        db.commit()
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/async-split").status_code == 200
        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
        assert check["findings"] == 1
        observations = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(observations) == 1
        assert observations[0]["status"] == "OBSERVED"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_open_never_ended_transaction_is_unplaced_and_placed_once_committed(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(sa.text("create table audit (id integer)"))
    app = FastAPI()
    held: list[tuple[Any, Any]] = []

    @app.post("/hold")
    def hold() -> dict[str, bool]:
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(sa.text("insert into orders (id) values (1)"))
        conn.execute(sa.text("insert into audit (id) values (1)"))
        held.append((conn, tx))
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        assert client.post("/hold").status_code == 200
        journal = handle.context.capture.journal
        assert journal is not None
        assert journal.status()["dropped"] == {}

        report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "INSUFFICIENT"
        assert check["eligibleRequests"] == 0
        assert check["findings"] == 0
        assert [o for o in report["observations"] if o["kind"] == KIND] == []

        for conn, tx in held:
            tx.commit()
            conn.close()
        held.clear()

        after_commit = insights_service(handle.context).report()
        check_after = next(c for c in after_commit["checks"] if c["kind"] == KIND)
        assert check_after["status"] == "EVALUATED"
        assert check_after["eligibleRequests"] == 1
        assert check_after["findings"] == 0
        assert [o for o in after_commit["observations"] if o["kind"] == KIND] == []
    finally:
        for conn, tx in held:
            tx.close()
            conn.close()
        handle.uninstall_capture()
        engine.dispose()
