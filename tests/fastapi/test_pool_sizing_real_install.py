"""The pool sizing report on a real install over real engines: the events, the pool facts, the leases and the captured
timeouts are the production ones."""

from __future__ import annotations

import asyncio
import gc
import json
import pathlib
import threading
from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.lowfootprint import LowFootprintService  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Row = dict[str, Any]
INSUFFICIENT, NO_RESIZE, SHORTEN = "INSUFFICIENT_EVIDENCE", "NO_RESIZE_NEEDED", "SHORTEN_HOLD_TIME_FIRST"


@pytest.fixture(autouse=True)
def clean_listeners(no_earlier_pools: None) -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


class Shop:
    def __init__(self, *engines: Any, **settings: Any) -> None:
        self.engines = engines
        self.release, self.holding = threading.Event(), threading.Semaphore(0)
        api = FastAPI()

        @api.get("/use/{index}")
        def use(index: int) -> None:
            with engines[index].connect() as conn:
                conn.exec_driver_sql("select 1")

        @api.get("/hold/{index}")
        def hold(index: int) -> None:
            """A remote call while the connection is held."""
            with engines[index].connect() as conn:
                conn.exec_driver_sql("select 1")
                self.holding.release()
                assert self.release.wait(20)

        chosen = {"runtime_journal_sources": ("http", "sql", "connection", "exception"), **settings}
        self.handle = install(
            api, enabled="ON", show_banner=False, config_scan=False, engines=list(engines), **chosen
        )  # fmt: skip
        self.context = self.handle.context
        self.client = TestClient(
            api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )  # fmt: skip

    def use(self, times: int, index: int = 0) -> None:
        assert {self.client.get(f"/use/{index}").status_code for _ in range(times)} == {200}

    def time_out(self, holders: int, index: int = 0) -> None:
        """Every connection is held outside SQL while one more caller gives up."""
        callers = [threading.Thread(target=self.client.get, args=(f"/hold/{index}",)) for _ in range(holders)]
        for caller in callers:
            caller.start()
        for _ in callers:
            assert self.holding.acquire(timeout=20)
        try:
            assert self.client.get(f"/use/{index}").status_code == 500
        finally:
            self.release.set()
            for caller in callers:
                caller.join(20)

    def report(self) -> Row:
        return insights_service(self.context).pool_sizing()

    def pools(self) -> list[Row]:
        return self.report()["pools"]


def engine(folder: pathlib.Path, name: str = "a", **options: Any) -> Any:
    chosen = {"poolclass": sa.pool.QueuePool, "pool_size": 2, "max_overflow": 0, "pool_timeout": 0.05, **options}
    return sa.create_engine(f"sqlite:///{folder / name}.db", **chosen)


def test_a_pool_that_was_never_full_needs_no_resize(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=3, max_overflow=4))
    shop.use(20)
    pool = shop.pools()[0]
    assert pool["status"] == NO_RESIZE
    assert (pool["currentMaximumPoolSize"], pool["connectionTimeoutMs"]) == (7, 50)
    observed = pool["observed"]
    assert (observed["captureActive"], observed["completedCheckouts"], observed["inFlightCheckouts"]) == (True, 20, 0)
    assert observed["peakActiveConnections"] == 1
    assert observed["p99ActiveConnections"] in {0, 1}
    assert 0 < observed["meanActiveConnections"] <= 1


def test_the_only_pool_that_timed_out_while_held_outside_sql_is_told_to_shorten_its_holds(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path))
    shop.time_out(holders=2)
    pool = shop.pools()[0]
    assert pool["status"] == SHORTEN
    assert "(led by `GET /hold/{index}`)" in pool["explanation"]
    assert pool["observed"]["poolTimeoutFailures"] is None


def test_a_timeout_beside_a_second_pool_decides_nothing(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path), engine(tmp_path, "b"))
    shop.use(20, index=1)
    shop.time_out(holders=2)
    assert [pool["status"] for pool in shop.pools()] == [INSUFFICIENT] * 2


def test_a_pool_of_one_connection_stays_undecided(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=1))
    shop.use(20)
    shop.time_out(holders=1)
    pool = shop.pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert "a pool was full at least once" in pool["explanation"]


def test_an_async_pool_of_one_connection_stays_undecided(tmp_path: pathlib.Path):
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    options: dict[str, Any] = {"poolclass": sa.pool.AsyncAdaptedQueuePool, "pool_size": 1, "max_overflow": 0}
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}", **options)
    shop = Shop(db)

    async def use() -> None:
        for _ in range(20):
            async with db.connect():
                pass
        await db.dispose()

    asyncio.run(use())
    pool = shop.pools()[0]
    assert (pool["status"], pool["currentMaximumPoolSize"]) == (INSUFFICIENT, 1)
    assert pool["observed"]["completedCheckouts"] == 20
    assert "a pool was full at least once" in pool["explanation"]


def test_a_leaked_connection_is_reported_at_its_own_pool(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5), engine(tmp_path, "b", pool_size=5))
    shop.use(20, index=1)
    leaked = shop.engines[0].connect()
    del leaked
    gc.collect()
    pools = shop.pools()
    assert [pool["status"] for pool in pools] == [SHORTEN, NO_RESIZE]
    assert "1 connection of this pool was garbage-collected without close()" in pools[0]["explanation"]


def test_the_checkouts_before_a_dispose_are_counted_and_the_report_says_so(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path))
    shop.use(3)
    kept = shop.engines[0].pool
    shop.engines[0].dispose()
    shop.use(4)
    pool = shop.pools()[0]
    assert kept is not shop.engines[0].pool
    assert pool["observed"]["completedCheckouts"] == 7
    text = "The counts include the checkouts of 1 earlier pool of this data source, since replaced or discarded."
    assert text in pool["limitations"]


def test_a_pool_without_a_limit_is_not_sized(tmp_path: pathlib.Path):
    null = sa.create_engine(f"sqlite:///{tmp_path / 'null.db'}", poolclass=sa.pool.NullPool)
    unbounded = (engine(tmp_path, "b", max_overflow=-1), engine(tmp_path, "c", pool_size=0))
    shop = Shop(null, sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool), *unbounded)
    pools = shop.pools()
    assert [pool["status"] for pool in pools] == [INSUFFICIENT] * 4
    assert ["This pool has no limit to size" in pool["explanation"] for pool in pools] == [True] * 4


def test_a_second_engine_over_the_same_pool_is_not_a_second_pool(tmp_path: pathlib.Path):
    first = engine(tmp_path, pool_size=5)
    shop = Shop(first, first.execution_options(isolation_level="AUTOCOMMIT"))
    shop.use(20, index=1)
    report = shop.report()
    assert report["total"] == 1
    assert report["pools"][0]["observed"]["completedCheckouts"] == 20


# ported: PoolSizingRecommendationServiceTests.usesExistingPoolsWithoutLazyInitSeparatesParallelFanOutFromNestingAndIsolatesPerPoolLeaks  # noqa: E501
def test_the_report_opens_no_connection_and_builds_no_pool(tmp_path: pathlib.Path):
    db = engine(tmp_path)
    shop = Shop(db)
    connects: list[object] = []
    sa.event.listen(db, "do_connect", lambda *args: connects.append(args))
    before = db.pool
    assert shop.report()["total"] == 1
    assert connects == []
    assert db.pool is before
    assert db.pool.checkedin() + db.pool.checkedout() == 0


# ported: PoolSizingRecommendationServiceTests.guardsNestedSelfDeadlockPoolNameCollisionsSmallQueueSamplesAndCredentialRedaction  # noqa: E501
@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_the_credentials_of_a_database_url_are_nowhere_in_the_report(exposure: str):
    pytest.importorskip("psycopg")
    url = "postgresql+psycopg://admin:hunter2@db.internal:5432/idle?password=pw2"
    text = json.dumps(Shop(sa.create_engine(url), expose_values=exposure).report())
    assert "db.internal:5432/idle" in text
    assert "hunter2" not in text
    assert "pw2" not in text
    assert "admin" not in text


def test_names_withheld_from_the_journal_leave_the_counts_unknown(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path), expose_values="METADATA_ONLY")
    shop.use(20)
    pool = shop.pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert pool["observed"]["completedCheckouts"] is None
    assert pool["explanation"] is None


def test_without_sqlalchemy_the_report_says_that_there_is_no_pool_library(monkeypatch: pytest.MonkeyPatch):
    shop = Shop()
    monkeypatch.setattr(sqla, "sqlalchemy_module", lambda: None)
    report = shop.report()
    assert report["poolLibraryPresent"] is False
    assert (report["total"], report["pools"]) == (0, [])


def test_low_footprint_mode_pauses_the_report_and_leaves_it_undecided(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5))
    shop.use(20)
    footprint = LowFootprintService(shop.context.capture.hooks)
    footprint.suspend()
    paused = shop.pools()[0]
    assert paused["observed"]["captureActive"] is False
    assert paused["headline"].endswith("(capture paused).")
    footprint.resume()
    shop.use(20)
    resumed = shop.pools()[0]
    assert resumed["observed"]["captureActive"] is True
    assert resumed["status"] == INSUFFICIENT
    assert "the capture was suspended" in resumed["explanation"]


@pytest.mark.parametrize(
    "off", [{"sql_trace_enabled": False}, {"panels": {"sql-trace": {"enabled": False}}}], ids=["flag", "panel"]
)
def test_with_sql_trace_off_the_pools_are_listed_and_not_judged(tmp_path: pathlib.Path, off: Row):
    pool = Shop(engine(tmp_path), **off).pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert pool["currentMaximumPoolSize"] == 2
    assert pool["observed"]["captureActive"] is False
