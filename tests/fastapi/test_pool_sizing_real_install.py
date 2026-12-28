"""The pool sizing report on a real install over real engines: the events, the pool facts, the leases and the captured
timeouts are the production ones."""

from __future__ import annotations

import asyncio
import gc
import json
import pathlib
import threading
import warnings
from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import internal  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.lowfootprint import LowFootprintService  # noqa: E402
from sharpit.engine.sqla import leases  # noqa: E402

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

    async def use() -> Row:
        for _ in range(20):
            async with db.connect():
                pass
        found = shop.pools()[0]
        await db.dispose()
        return found

    pool = asyncio.run(use())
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


# --- the evidence of one pool ---


def rebuilt(folder: pathlib.Path, first: Row, second: Row, before: int, after: int) -> Row:
    """The report on an engine that was made again under the URL of one that no longer exists."""
    shop = Shop()
    registry = shop.context.capture.engine_registry
    for options, times in ((first, before), (second, after)):
        db = engine(folder, **options)
        registry.add(db)
        for _ in range(times):
            db.connect().close()
        found = shop.pools()
        db.dispose()
        del db
        gc.collect()
    assert len(found) == 1
    return found[0]


def test_the_checkouts_of_an_earlier_engine_do_not_support_a_conclusion_on_the_one_that_replaced_it(
    tmp_path: pathlib.Path,
):
    pool = rebuilt(tmp_path, {"pool_size": 20}, {"pool_size": 2}, before=35, after=2)
    assert pool["currentMaximumPoolSize"] == 2
    assert pool["status"] == INSUFFICIENT
    assert pool["observed"]["completedCheckouts"] == 2
    assert "(2 of 20 checkouts)" in pool["headline"]
    assert any("35 recorded checkouts are of earlier pools" in text for text in pool["limitations"])


def test_after_a_dispose_only_the_checkouts_of_the_new_pool_are_counted(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path))
    shop.use(3)
    kept = shop.engines[0].pool
    shop.engines[0].dispose()
    shop.use(4)
    pool = shop.pools()[0]
    assert kept is not shop.engines[0].pool
    assert pool["observed"]["completedCheckouts"] == 4
    assert any("3 recorded checkouts are of earlier pools" in text for text in pool["limitations"])


def test_a_new_pool_has_no_connections_in_use_from_the_one_it_replaced(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5))
    shop.use(25)
    shop.engines[0].dispose()
    pool = shop.pools()[0]
    assert pool["observed"]["peakActiveConnections"] == 0
    assert pool["observed"]["p99ActiveConnections"] is None
    assert pool["observed"]["completedCheckouts"] == 0
    assert pool["status"] == INSUFFICIENT


def test_a_failed_connect_of_an_earlier_pool_is_not_counted_for_the_new_one(tmp_path: pathlib.Path):
    folder = tmp_path / "later"
    shop = Shop(engine(folder))
    with pytest.raises(sa.exc.OperationalError):
        shop.engines[0].connect()
    folder.mkdir()
    assert shop.pools()[0]["observed"]["connectionErrors"] == 1
    shop.engines[0].dispose()
    shop.use(1)
    assert shop.pools()[0]["observed"]["connectionErrors"] == 0


def test_a_checkout_of_a_replaced_pool_that_is_still_used_is_not_counted_for_the_new_one(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path))
    shop.use(1)
    replaced = shop.engines[0].pool
    shop.engines[0].dispose()
    shop.use(1)
    for _ in range(3):
        replaced.connect().close()
    assert shop.pools()[0]["observed"]["completedCheckouts"] == 1


@pytest.mark.parametrize("kept", [True, False], ids=["replaced-pool-kept", "replaced-pool-collected"])
def test_the_leak_of_an_earlier_pool_is_named_as_such_and_blocks_a_conclusion(tmp_path: pathlib.Path, kept: bool):
    shop = Shop(engine(tmp_path, pool_size=5))
    leaked = shop.engines[0].connect()
    del leaked
    gc.collect()
    shop.use(25)
    assert shop.pools()[0]["status"] == SHORTEN
    earlier = shop.engines[0].pool if kept else None
    shop.engines[0].dispose()
    gc.collect()
    shop.use(25)
    pool = shop.pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert "1 connection of earlier pools of this data source was garbage-collected" in pool["explanation"]
    assert pool["observed"]["staleOrIncomplete"] is True
    assert "of this pool was garbage-collected" not in pool["explanation"]
    assert (earlier is not None) is kept


def test_the_insights_do_not_list_a_replaced_pool_because_it_leaked(tmp_path: pathlib.Path):
    """The record of the leak is for the sizing report: ``pool-demand`` lists the pools at which a caller can wait."""
    shop = Shop(engine(tmp_path, pool_size=5))
    leaked = shop.engines[0].connect()
    del leaked
    gc.collect()
    shop.engines[0].dispose()
    gc.collect()
    shop.use(1)
    pools = insights_service(shop.context).pool_facts()
    assert len(pools.known) == 1
    assert pools.left_out is True


def leak(db: Any) -> None:
    held = db.connect()
    del held
    gc.collect()


def leak_and_replace(db: Any, times: int) -> None:
    """Each pool leaks one connection, was never full and is gone afterwards."""
    for _ in range(times):
        leak(db)
        db.dispose()
        gc.collect()


@pytest.fixture
def frozen_heap() -> Iterator[None]:
    """For a test that collects once for each pool: what the process already holds is left out of each collection.

    It stays frozen only where conftest froze the collected tests, which ``gc.unfreeze()`` would bring back: in a run
    that holds a timing file, the budgets after this test need the whole heap.
    """
    frozen = gc.get_freeze_count()
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        if not frozen:
            gc.unfreeze()


def pool_demand(shop: Shop) -> str:
    return next(c for c in insights_service(shop.context).report()["checks"] if c["kind"] == "pool-demand")["reason"]


@pytest.mark.usefixtures("frozen_heap")
def test_pools_that_only_leaked_do_not_push_out_the_record_of_a_full_one(tmp_path: pathlib.Path):
    """``pool-demand`` answers from the pools at which a caller may have waited, however many others leaked."""
    shop = Shop(engine(tmp_path, pool_size=1), engine(tmp_path, "b", pool_size=5), engine(tmp_path, "c", pool_size=5))
    shop.use(1)
    shop.engines[0].dispose()
    gc.collect()
    leak_and_replace(shop.engines[1], 64)
    shop.use(1, index=2)
    facts = insights_service(shop.context).pool_facts()
    assert [(f.maximum, f.most) for f in facts.known if not f.current] == [(1, 1)]
    assert facts.gaps == ()
    assert "1 data source is undecided: a pool was full at least once" in pool_demand(shop)


@pytest.mark.usefixtures("frozen_heap")
def test_the_leaks_of_many_replaced_pools_are_all_counted_and_leave_other_pools_alone(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5), engine(tmp_path, "b", pool_size=5))
    leak_and_replace(shop.engines[0], 66)
    shop.use(20)
    shop.use(20, index=1)
    leaky, clean = shop.pools()
    assert clean["status"] == NO_RESIZE
    assert leaky["status"] == INSUFFICIENT
    assert "66 connections of earlier pools of this data source were garbage-collected" in leaky["explanation"]


@pytest.mark.usefixtures("frozen_heap")
def test_past_the_bound_on_leak_records_the_report_says_so(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5), engine(tmp_path, "b", pool_size=5))
    leak_and_replace(shop.engines[0], 1)
    # fill the records up to the bound with a pool of no data source, instead of making that many engines
    other = sa.create_engine("sqlite://")
    leases._leaks.extend([leases.PoolMarks(other.pool)] * (leases.MAX_LEAKS - 1))  # pyright: ignore[reportPrivateUsage]
    leak_and_replace(shop.engines[0], 2)
    shop.use(20, index=1)
    leaky, clean = shop.pools()
    bound = "More than 1,024 replaced pools leaked connections, and the oldest records were given up"
    assert any(bound in text for text in leaky["limitations"])
    assert any(bound in text for text in clean["limitations"])
    assert any("At least 2 connections of earlier pools" in text for text in leaky["limitations"])
    assert clean["status"] == NO_RESIZE
    assert clean["observed"]["staleOrIncomplete"] is True


def test_the_leak_of_a_pool_replaced_during_the_read_is_not_said_to_be_of_the_new_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    shop = Shop(engine(tmp_path, pool_size=5))
    leak(shop.engines[0])
    service = insights_service(shop.context)
    read = service.pool_facts

    def replaced_first() -> Any:
        shop.engines[0].dispose()
        gc.collect()
        return read()

    monkeypatch.setattr(service, "pool_facts", replaced_first)
    pool = service.pool_sizing()["pools"][0]
    assert pool["status"] == INSUFFICIENT
    assert any("1 connection of earlier pools of this data source" in text for text in pool["limitations"])


@pytest.mark.parametrize("case", ["paused", "null-pool", "no-overflow-limit"])
def test_the_leak_of_a_pool_that_is_not_judged_is_among_its_limitations(tmp_path: pathlib.Path, case: str):
    options: Row = {"null-pool": {}, "no-overflow-limit": {"max_overflow": -1}}.get(case, {"pool_size": 5})
    db = (
        sa.create_engine(f"sqlite:///{tmp_path / 'a.db'}", poolclass=sa.pool.NullPool)
        if case == "null-pool"
        else engine(tmp_path, **options)
    )
    shop = Shop(db)
    leak(db)
    if case == "paused":
        LowFootprintService(shop.context.capture.hooks).suspend()
    pool = shop.pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert "1 connection of this pool was garbage-collected without close()." in pool["limitations"]


def test_a_failed_connect_of_sharpits_own_read_leaves_the_data_source_undecided_after_a_dispose(
    tmp_path: pathlib.Path,
):
    """Nobody else used the pool, so only the failure can learn which data source it was."""
    folder = tmp_path / "later"
    shop = Shop(engine(folder, pool_size=5))
    with internal(), pytest.raises(sa.exc.OperationalError):
        shop.engines[0].connect()
    folder.mkdir()
    shop.engines[0].dispose()
    gc.collect()
    shop.use(20)
    pool = shop.pools()[0]
    assert pool["status"] == INSUFFICIENT
    assert "at an earlier pool of this data source, a connect failed" in pool["explanation"]
    assert pool["observed"]["connectionErrors"] == 0


def test_a_connection_that_is_still_held_is_counted_for_its_pool(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=5))
    with shop.engines[0].connect():
        during = shop.pools()[0]["observed"]["inFlightCheckouts"]
        shop.engines[0].dispose()
        after = shop.pools()[0]["observed"]["inFlightCheckouts"]
    assert (during, after) == (1, 0)


def test_what_blocks_a_conclusion_until_the_application_restarts_is_said_to(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path, pool_size=2), engine(tmp_path, "b", pool_size=5))
    with shop.engines[0].connect(), shop.engines[0].connect():
        pass
    leak(shop.engines[1])
    for index in (0, 1):
        shop.engines[index].dispose()
        gc.collect()
        shop.use(20, index=index)
    pools = shop.pools()
    assert [pool["status"] for pool in pools] == [INSUFFICIENT] * 2
    assert ["until the application restarts" in pool["explanation"] for pool in pools] == [True] * 2


def test_a_leaked_async_connection_is_reported_when_nothing_else_was_recorded(tmp_path: pathlib.Path):
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}", poolclass=sa.pool.AsyncAdaptedQueuePool)
    shop = Shop(db)

    async def leak() -> Row:
        held = await db.connect()
        del held
        gc.collect()
        found = shop.pools()[0]
        await db.dispose()
        return found

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pool = asyncio.run(leak())
    assert pool["status"] == SHORTEN
    assert "1 connection of this pool was garbage-collected without close()" in pool["explanation"]


def test_checkouts_whose_names_are_withheld_are_not_called_missing(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path), expose_values="METADATA_ONLY")
    shop.use(25)
    pool = shop.pools()[0]
    assert "no checkouts recorded" not in pool["headline"]
    assert "(checkouts that cannot be assigned to a pool)" in pool["headline"]
    assert any("25 connection events" in text for text in pool["limitations"])


def test_withheld_checkouts_name_the_exposure_and_advise_no_traffic(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path), expose_values="METADATA_ONLY")
    shop.use(25)
    pool = shop.pools()[0]
    reasons = [text for text in pool["limitations"] if "recorded checkouts are withheld" in text]
    assert len(reasons) == 1
    assert "METADATA_ONLY exposure (SHARPIT_EXPOSE_VALUES)" in reasons[0]
    assert "More traffic does not change that" in reasons[0]
    assert not [step for step in pool["validationSteps"] if step.startswith("Drive representative")]
    assert pool["validationSteps"][0].startswith("Traffic is not counted under METADATA_ONLY exposure")
    assert "The explanation is withheld under METADATA_ONLY exposure." in pool["limitations"]


def test_readable_checkouts_name_no_exposure(tmp_path: pathlib.Path):
    pool = Shop(engine(tmp_path)).pools()[0]
    assert "SHARPIT_EXPOSE_VALUES" not in json.dumps(pool)
    assert pool["validationSteps"][0].startswith("Drive representative")


def test_a_sql_trace_that_is_off_is_the_reason_also_while_the_recording_is_paused(tmp_path: pathlib.Path):
    shop = Shop(engine(tmp_path), sql_trace_enabled=False)
    LowFootprintService(shop.context.capture.hooks).suspend()
    pool = shop.pools()[0]
    assert "SHARPIT_SQL_TRACE_ENABLED=false" in pool["explanation"]
    assert pool["headline"].endswith("(capture inactive).")
