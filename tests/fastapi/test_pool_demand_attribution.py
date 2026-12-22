"""Which pool a timeout is attributed to, and what a pool that is gone still says, on a real install over real engines.

SQLAlchemy names no pool when a checkout times out: a name is proven by excluding every other pool, or not given."""

from __future__ import annotations

import asyncio
import gc
import pathlib
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.sqla import leases  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Row = dict[str, Any]
UNKNOWN_POOL = "Unknown connection pool"
CLEAN = "never had every connection in use"
TICK = 0.05  # longer than one step of the system clock, which dates the pools and the exceptions


@pytest.fixture(autouse=True)
def clean_listeners(no_earlier_pools: None) -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


class Shop:
    """An application over several engines, each with a small pool of its own."""

    def __init__(self, folder: pathlib.Path, *names: str, registered: tuple[str, ...] | None = None) -> None:
        self.folder = folder
        self.engines = {name: self.engine(name) for name in names}
        api = FastAPI()

        @api.get("/exhaust/{name}")
        def exhaust(name: str) -> None:
            self.exhaust(self.engines[name])

        @api.get("/replace/{name}")
        def replace(name: str) -> None:
            self.exhaust(self.engines[name], before_release=self.engines[name].dispose)

        self.handle = install(
            api, enabled="ON", show_banner=False, config_scan=False,
            engines=[self.engines[name] for name in (names if registered is None else registered)],
            runtime_journal_sources=("http", "sql", "connection", "exception"),
        )  # fmt: skip
        self.client = TestClient(
            api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )  # fmt: skip

    def engine(self, name: str, **options: Any) -> Any:
        chosen = {"pool_size": 2, "max_overflow": 0, "pool_timeout": 0.05, **options}
        return sa.create_engine(f"sqlite:///{self.folder / name}.db", **chosen)

    def register(self, name: str) -> None:
        """As a first ``Engine.connect()`` does: ``install(engines=...)`` keeps its engines alive."""
        self.handle.context.capture.engine_registry.add(self.engines[name])

    def exhaust(self, engine: Any, before_release: Callable[[], None] = lambda: None) -> None:
        """Take every connection, then ask for one more. ``raw_connection`` registers no engine."""
        held: list[Any] = []
        try:
            while True:
                held.append(engine.raw_connection())
        finally:
            before_release()
            for conn in held:
                conn.close()

    def fill(self, name: str) -> None:
        """Every connection in use at once, and nobody waiting."""
        with self.engines[name].connect(), self.engines[name].connect():
            pass

    def use(self, name: str) -> None:
        with self.engines[name].connect():
            pass

    def time_out(self, name: str) -> None:
        assert self.client.get(f"/exhaust/{name}").status_code == 500
        time.sleep(TICK)

    def collect(self, name: str) -> None:
        """The application drops the engine without ``dispose()``."""
        pool = weakref.ref(self.engines.pop(name).pool)
        gc.collect()
        assert pool() is None

    def name(self, name: str) -> str:
        found = self.handle.context.capture.engine_registry.name_of_pool(self.engines[name].pool)
        assert found is not None
        return found

    def reason(self) -> str:
        report = insights_service(self.handle.context).report()
        return next(c for c in report["checks"] if c["kind"] == "pool-demand")["reason"] or ""

    def findings(self) -> list[Row]:
        report = insights_service(self.handle.context).report()
        return [o for o in report["observations"] if o["kind"] == "pool-demand"]

    def only(self) -> Row:
        rows = self.findings()
        assert len(rows) == 1
        return rows[0]

    def subjects(self) -> list[str]:
        return [row["subject"] for row in self.findings()]


def test_a_wait_at_a_pool_that_was_then_replaced_is_never_reported_as_none(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    engine = shop.engines["a"] = shop.engine("a", pool_timeout=20)
    shop.register("a")
    held = [engine.connect(), engine.connect()]
    waited: list[float] = []

    def caller() -> None:
        started = time.perf_counter()
        with engine.connect():
            waited.append(time.perf_counter() - started)

    waiter = threading.Thread(target=caller)
    waiter.start()
    waiter.join(0.2)
    for conn in held:
        conn.close()
    waiter.join(20)
    engine.dispose()
    shop.use("a")
    assert waited[0] > 0.1
    assert CLEAN not in shop.reason()


def test_a_clean_pool_still_reads_as_clean_after_its_engine_was_disposed(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    for _ in range(3):
        shop.use("a")
        shop.engines["a"].dispose()
        gc.collect()
    assert f"1 data source {CLEAN}" in shop.reason()


def test_a_timeout_is_still_reported_after_its_engine_was_disposed(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.time_out("a")
    before = shop.subjects()
    shop.engines["a"].dispose()
    gc.collect()
    for _ in range(3):
        shop.use("a")
    assert before == [shop.name("a")]
    assert shop.subjects() == before


def test_a_pool_that_is_replaced_before_its_first_release_keeps_its_name(tmp_path: pathlib.Path):
    """The second pool of the engine: registering the engine named only the first."""
    shop = Shop(tmp_path, "a")
    shop.engines["a"].dispose()
    assert shop.client.get("/replace/a").status_code == 500
    gc.collect()
    shop.use("a")
    assert shop.subjects() == [shop.name("a")]


def test_a_discovered_engine_names_the_pool_that_registered_it(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    engine = shop.engines["a"] = shop.engine("a", pool_size=1)
    held = engine.connect()
    shop.time_out("a")
    engine.dispose()
    held.close()
    del held
    gc.collect()
    shop.use("a")
    assert shop.subjects() == [shop.name("a")]


def test_the_record_of_a_pool_that_is_gone_is_bounded_and_keeps_nothing_alive(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    pools: list[weakref.ref[Any]] = []
    for _ in range(80):
        engine = shop.engine("passing", pool_size=1)
        engine.raw_connection().close()
        pools.append(weakref.ref(engine.pool))
        del engine
    gc.collect()
    facts = leases.pool_facts(shop.handle.context)
    assert [pool() for pool in pools] == [None] * 80
    assert len(facts.others) == 64
    assert facts.forgotten_ms > 0


def test_healthy_pools_that_are_gone_leave_no_record(tmp_path: pathlib.Path):
    """An application that opens many short-lived engines does not lose the records that matter."""
    shop = Shop(tmp_path, "a")
    shop.use("a")
    for _ in range(80):
        engine = shop.engine("passing")
        engine.raw_connection().close()
        del engine
    gc.collect()
    assert leases.pool_facts(shop.handle.context).others == ()
    assert f"1 data source {CLEAN}" in shop.reason()


def test_a_timeout_of_a_registered_engine_that_is_gone_keeps_its_name(tmp_path: pathlib.Path):
    """The healthy pool filled only afterwards, so it had a free connection while the other's caller waited."""
    shop = Shop(tmp_path, "gone", "healthy", registered=("healthy",))
    shop.register("gone")
    gone = shop.name("gone")
    shop.time_out("gone")
    shop.collect("gone")
    shop.fill("healthy")
    assert shop.subjects() == [gone]


def test_a_timeout_of_an_unregistered_engine_that_is_gone_is_never_blamed_on_a_survivor(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "gone", "healthy", registered=("healthy",))
    shop.time_out("gone")
    shop.collect("gone")
    shop.fill("healthy")
    row = shop.only()
    assert row["subject"] == UNKNOWN_POOL
    assert "a pool of an engine that is not registered" in row["sentence"]
    assert shop.name("healthy") not in row["sentence"]


def test_a_timeout_is_attributed_when_the_other_pool_provably_had_a_free_connection(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "busy", "quiet")
    shop.use("quiet")
    shop.time_out("busy")
    assert shop.subjects() == [shop.name("busy")]


def test_a_timeout_is_attributed_past_a_pool_that_was_never_used(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "busy", "unused")
    shop.time_out("busy")
    assert shop.subjects() == [shop.name("busy")]


def test_a_timeout_that_two_full_pools_can_have_caused_names_no_owner_and_lists_both(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a", "b")
    shop.fill("b")
    shop.time_out("a")
    rows = shop.findings()
    assert [row["subject"] for row in rows] == [UNKNOWN_POOL]
    assert f"`{shop.name('a')}`" in rows[0]["sentence"]
    assert f"`{shop.name('b')}`" in rows[0]["sentence"]


def test_a_timeout_that_no_observed_pool_can_have_caused_says_that_another_one_exists(tmp_path: pathlib.Path):
    """Every connection of the exhausted pool was taken before the capture began, so none of its events was seen."""
    early = sa.create_engine(f"sqlite:///{tmp_path / 'early.db'}", pool_size=1, max_overflow=0, pool_timeout=0.05)
    held = early.raw_connection()
    shop = Shop(tmp_path, "a")
    shop.engines["early"] = early
    shop.use("a")
    shop.time_out("early")
    row = shop.only()
    held.close()
    assert row["subject"] == UNKNOWN_POOL
    assert "a pool that sharpit did not observe" in row["sentence"]
    assert shop.name("a") not in row["sentence"]


def test_a_pool_that_is_full_while_it_connects_is_the_one_that_timed_out(tmp_path: pathlib.Path):
    """No event marks the pool as full before the slow connect ends, and the timeout is recorded earlier."""
    shop = Shop(tmp_path, "quiet")
    connecting, answer = threading.Event(), threading.Event()
    engine = shop.engines["slow"] = shop.engine("slow")
    shop.register("slow")

    def slowly(*_: object) -> None:
        connecting.set()
        assert answer.wait(20)

    held = engine.raw_connection()
    sa.event.listen(engine, "do_connect", slowly)
    second = threading.Thread(target=lambda: engine.raw_connection().close())
    second.start()
    assert connecting.wait(20)
    try:
        shop.time_out("slow")
    finally:
        answer.set()
        second.join(20)
        held.close()
    assert shop.subjects() == [shop.name("slow")]


def test_more_replaced_pools_than_are_remembered_leave_the_wait_unknown(tmp_path: pathlib.Path):
    """The first pool of ``a`` was full. Its record is given up for those of the engines that came after it."""
    shop = Shop(tmp_path, "a")
    shop.fill("a")
    shop.engines["a"].dispose()
    for _ in range(80):
        engine = shop.engine("passing", pool_size=1)
        engine.raw_connection().close()
        del engine
    gc.collect()
    shop.use("a")
    assert CLEAN not in shop.reason()


def test_a_timeout_among_more_pools_than_are_remembered_has_no_owner(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a", "gone", registered=("a",))
    shop.fill("a")
    shop.time_out("gone")
    shop.collect("gone")
    for _ in range(80):
        engine = shop.engine("passing", pool_size=1)
        engine.raw_connection().close()
        del engine
    gc.collect()
    row = shop.only()
    assert row["subject"] == UNKNOWN_POOL
    assert "a pool that sharpit did not observe" in row["sentence"]


def test_a_finding_says_that_an_unseen_pool_cannot_be_excluded(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.time_out("a")
    limitations = " ".join(shop.only()["limitations"])
    assert "A pool that sharpit did not observe cannot be excluded" in limitations


def test_a_threaded_queue_pool_that_times_out_is_named(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    released = threading.Event()
    ready = threading.Barrier(3)

    def hold() -> None:
        with shop.engines["a"].connect():
            ready.wait(20)
            assert released.wait(20)

    holders = [threading.Thread(target=hold) for _ in range(2)]
    for holder in holders:
        holder.start()
    ready.wait(20)
    try:
        shop.time_out("a")
    finally:
        released.set()
        for holder in holders:
            holder.join(20)
    assert shop.subjects() == [shop.name("a")]


def test_an_async_queue_pool_that_times_out_is_named(tmp_path: pathlib.Path):
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    options: dict[str, Any] = {"poolclass": sa.pool.AsyncAdaptedQueuePool, "pool_size": 1, "max_overflow": 0}
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}", pool_timeout=0.05, **options)
    shop = Shop(tmp_path)
    shop.handle.context.capture.engine_registry.add(engine)
    store = shop.handle.context.capture.exceptions

    async def exhaust() -> None:
        async with engine.connect():
            try:
                await engine.connect()
            except sa.exc.TimeoutError as exc:
                store.record(exc, "log", None, "main")
        await engine.dispose()

    asyncio.run(exhaust())
    assert len(shop.subjects()) == 1
    assert shop.subjects() != [UNKNOWN_POOL]
