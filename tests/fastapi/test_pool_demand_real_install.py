"""``pool-demand`` on a real install over real engines, so the events, the pool facts, the leases and the captured
timeouts are the production ones (BootUI ``HikariPoolTimeoutCaptureTests``).

SQLAlchemy does not say which pool a timeout came from: every timeout is in one finding, which lists the pools."""

from __future__ import annotations

import asyncio
import gc
import json
import pathlib
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI, HTTPException  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import internal  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.sqla import leases  # noqa: E402
from sharpit.fastapi.capture import HOOK_SQLA_LISTENERS  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Row = dict[str, Any]
SUBJECT = "Connection pools of this process"
CLEAN = (
    "For 1 data source, no checkout timeout was recorded, and no recorded checkout found every connection in use. "
    "A wait while connection attempts were failing is not seen."
)
LIMITS = "limited to 2 connections, pool timeout 50 ms"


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

        @api.get("/busy/{name}")
        def busy(name: str) -> None:
            for _ in range(6):
                self.use(name)
            self.exhaust(self.engines[name])

        @api.get("/handled/{name}")
        def handled(name: str) -> None:
            try:
                self.exhaust(self.engines[name])
            except sa.exc.TimeoutError as exc:
                raise HTTPException(503) from exc

        @api.get("/wrapped/{name}")
        def wrapped(name: str) -> None:
            try:
                self.exhaust(self.engines[name])
            except sa.exc.TimeoutError as exc:
                raise RuntimeError("no connection") from exc

        @api.get("/use/{name}")
        def use(name: str) -> None:
            self.use(name)

        self.handle = install(
            api, enabled="ON", show_banner=False, config_scan=False,
            engines=[self.engines[name] for name in (names if registered is None else registered)],
            runtime_journal_sources=("http", "sql", "connection", "exception"),
        )  # fmt: skip
        self.context = self.handle.context
        self.client = TestClient(
            api, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )  # fmt: skip

    def engine(self, name: str, **options: Any) -> Any:
        chosen = {"pool_size": 2, "max_overflow": 0, "pool_timeout": 0.05, **options}
        return sa.create_engine(f"sqlite:///{self.folder / name}.db", **chosen)

    def register(self, name: str, engine: Any = None) -> None:
        """As a first ``Engine.connect()`` does: ``install(engines=...)`` keeps its engines alive."""
        if engine is not None:
            self.engines[name] = engine
        self.context.capture.engine_registry.add(self.engines[name])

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

    def make_wait(self, name: str) -> None:
        """One caller waits for a connection, and gets it."""
        engine, waited = self.engines[name], list[float]()
        held = [engine.connect(), engine.connect()]

        def caller() -> None:
            started = time.perf_counter()
            with engine.connect():
                waited.append(time.perf_counter() - started)

        waiter = threading.Thread(target=caller)
        waiter.start()
        waiter.join(0.1)
        for conn in held:
            conn.close()
        waiter.join(20)
        assert waited[0] > 0.05

    def time_out(self, name: str, route: str = "exhaust") -> None:
        assert self.client.get(f"/{route}/{name}").status_code == 500

    def collect(self, name: str) -> None:
        """The application drops the engine without ``dispose()``."""
        pool = weakref.ref(self.engines.pop(name).pool)
        deadline = time.monotonic() + 5
        while pool() is not None and time.monotonic() < deadline:  # a worker thread reports before it lets go of a call
            gc.collect()
            time.sleep(0.01)
        assert pool() is None

    def name(self, name: str) -> str:
        found = self.context.capture.engine_registry.name_of_pool(self.engines[name].pool)
        assert found is not None
        return found

    def reason(self) -> str:
        report = insights_service(self.context).report()
        return next(c for c in report["checks"] if c["kind"] == "pool-demand")["reason"] or ""

    def findings(self) -> list[Row]:
        report = insights_service(self.context).report()
        return [o for o in report["observations"] if o["kind"] == "pool-demand"]

    def only(self) -> Row:
        rows = self.findings()
        assert len(rows) == 1
        return rows[0]

    def cells(self) -> list[list[str]]:
        return [row["cells"] for row in insights_service(self.context).insight(self.only()["id"])["rows"]]


class Connecting:
    """An engine of three connections, one held and two still being opened, which then fail with an ``OSError``."""

    def __init__(self, shop: Shop, name: str, **options: Any) -> None:
        self.answer, self.started = threading.Event(), threading.Semaphore(0)
        engine = shop.engine(name, pool_size=3, **options)
        shop.register(name, engine)
        self.held = engine.raw_connection()
        sa.event.listen(engine, "do_connect", self._refuse)
        self.callers = [threading.Thread(target=self._connect, args=(engine,)) for _ in range(2)]

    def _refuse(self, *_: object) -> None:
        if self.answer.is_set():
            return
        self.started.release()
        assert self.answer.wait(20)
        raise OSError("refused")

    def _connect(self, engine: Any) -> None:
        with pytest.raises(OSError, match="refused"):
            engine.raw_connection()

    def __enter__(self) -> None:
        for caller in self.callers:
            caller.start()
        for _ in self.callers:
            assert self.started.acquire(timeout=20)

    def __exit__(self, *_: object) -> None:
        self.answer.set()
        for caller in self.callers:
            caller.join(20)
        self.held.close()


# --- a timeout is never given to a pool ---


def test_a_timeout_while_connections_are_still_opened_is_not_given_to_a_healthy_pool(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "healthy")
    shop.fill("healthy")
    with Connecting(shop, "slow"):
        shop.time_out("slow")
    row = shop.only()
    assert row["subject"] == SUBJECT
    assert f"`{shop.name('slow')}` (limited to 3 connections" in row["sentence"]
    assert f"`{shop.name('healthy')}` (limited to 2 connections" in row["sentence"]


def test_no_pool_reads_as_free_of_waits_while_the_window_holds_a_timeout(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    with Connecting(shop, "slow"):
        shop.time_out("slow")
    assert "1 data source is undecided: a checkout timed out, and" in shop.reason()
    assert f"The one pool observed in this process: `{shop.name('slow')}`" in shop.only()["sentence"]


def test_a_pool_made_again_with_another_limit_does_not_take_over_the_old_timeouts(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    shop.register("a", shop.engine("a"))
    shop.time_out("a")
    shop.collect("a")
    shop.register("a", shop.engine("a", pool_size=20, pool_timeout=30))
    shop.use("a")
    sentence, name = shop.only()["sentence"], shop.name("a")
    assert f"`{name}`, a pool since replaced or discarded ({LIMITS}, at least 2 seen checked out at once)" in sentence
    assert (
        f"`{name}` (limited to 20 connections, pool timeout 30000 ms, at least 1 seen checked out at once)" in sentence
    )


def test_the_checkouts_of_a_route_count_the_connections_it_got(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a", "b")
    shop.fill("b")
    shop.time_out("a", "busy")
    cells = {row[0]: row[1:3] for row in shop.cells()}
    assert cells["GET /busy/{name}"] == ["8", "1"]


def test_a_clock_that_is_set_back_does_not_give_the_timeout_to_another_pool(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    shop = Shop(tmp_path, "full", "other")
    shop.fill("other")
    time.sleep(0.4)
    seconds, nanos, back = time.time, time.time_ns, [0.0]
    monkeypatch.setattr(time, "time", lambda: seconds() - back[0])
    monkeypatch.setattr(time, "time_ns", lambda: nanos() - int(back[0] * 1e9))
    held = [shop.engines["full"].raw_connection() for _ in range(2)]
    back[0] = 0.2
    shop.time_out("full")
    for conn in held:
        conn.close()
    assert [row["subject"] for row in shop.findings()] == [SUBJECT]


@pytest.mark.parametrize(
    ("gap", "reason"),
    [
        ("cleared", "the recording was cleared"),
        ("suspended", "the capture was suspended"),
        ("listeners-off", "the capture was suspended"),
    ],
)
def test_a_wait_that_the_window_does_not_hold_is_unknown(tmp_path: pathlib.Path, gap: str, reason: str):
    shop = Shop(tmp_path, "a")
    shop.register("a", shop.engine("a", pool_timeout=0.3))
    wiring = shop.context.capture.wiring
    with internal():  # the pool is known before the gap, and the window holds no checkout yet
        shop.use("a")
    if gap == "suspended":
        wiring.suspend_hook(HOOK_SQLA_LISTENERS)
    elif gap == "listeners-off":
        sqla.remove(shop.context)
    shop.make_wait("a")
    if gap == "suspended":
        wiring.resume_hook(HOOK_SQLA_LISTENERS)
    elif gap == "listeners-off":
        sqla.add(shop.context, statements=True, discovery=True)
    else:
        shop.context.capture.journal.discard()
    time.sleep(0.4)  # longer than the pool timeout: the wait is long over when the next checkout is recorded
    shop.use("a")
    assert "1 data source is undecided: " in shop.reason()
    assert reason in shop.reason()


def test_a_clean_pool_of_a_cleared_window_is_not_called_free_of_waits(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.use("a")
    shop.context.capture.journal.discard()
    shop.use("a")
    assert "1 data source is undecided: the recording was cleared" in shop.reason()


def test_a_pool_that_was_full_before_the_first_recorded_checkout_leaves_the_wait_unknown(tmp_path: pathlib.Path):
    """The first recorded caller can have waited, and then connected for longer than the pool timeout."""
    shop = Shop(tmp_path)
    engine = shop.engine("a", pool_timeout=0.2)
    shop.register("a", engine)
    with internal():
        shop.fill("a")
    time.sleep(0.3)
    shop.use("a")
    assert "1 data source is undecided: a pool was full at least once" in shop.reason()


# --- a timeout is always reported, with the pools ---


def test_a_timeout_that_leaves_the_handler_is_reported_with_its_route(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.time_out("a")
    row = shop.only()
    assert row["sentence"].startswith("At least 1 checkout timed out: 1 on `GET /exhaust/{name}`. ")
    assert "SQLAlchemy does not report which pool a timeout came from." in row["sentence"]
    assert f"`{shop.name('a')}` ({LIMITS}, at least 2 seen checked out at once)" in row["sentence"]
    assert "Median hold by data source name: `" in row["sentence"]
    assert shop.cells()[0][:3] == ["GET /exhaust/{name}", "2", "1"]


def test_two_engines_of_which_one_was_full_are_both_listed_with_what_tells_them_apart(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "full", "quiet")
    shop.use("quiet")
    shop.time_out("full")
    row = shop.only()
    assert row["subject"] == SUBJECT
    assert f"`{shop.name('full')}` ({LIMITS}, at least 2 seen checked out at once)" in row["sentence"]
    assert f"`{shop.name('quiet')}` ({LIMITS}, at least 1 seen checked out at once)" in row["sentence"]


def test_a_timeout_the_application_wraps_in_its_own_error_is_reported(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.time_out("a", "wrapped")
    assert shop.only()["sentence"].startswith("At least 1 checkout timed out: 1 on `GET /wrapped/{name}`. ")


def test_a_timeout_is_still_reported_after_its_engine_was_disposed(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.time_out("a", "replace")
    gc.collect()
    shop.use("a")
    sentence, name = shop.only()["sentence"], shop.name("a")
    assert f"`{name}`, a pool since replaced or discarded ({LIMITS}, at least 2 seen checked out at once)" in sentence
    assert f"`{name}` ({LIMITS}, at least 1 seen checked out at once)" in sentence


def test_a_timeout_is_still_reported_after_its_engine_was_collected(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "gone", "healthy", registered=("healthy",))
    shop.register("gone")
    gone = shop.name("gone")
    shop.time_out("gone")
    shop.collect("gone")
    assert f"`{gone}`, a pool since replaced or discarded ({LIMITS}" in shop.only()["sentence"]


def test_a_pool_of_an_engine_that_is_not_registered_is_listed_without_a_name(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "other", "idle", registered=("idle",))
    shop.use("idle")
    shop.time_out("other")
    assert f"a pool of an engine that is not registered ({LIMITS}" in shop.only()["sentence"]
    assert "1 data source is undecided: a checkout timed out" in shop.reason()


def test_a_threaded_queue_pool_that_times_out_is_reported(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    released, ready = threading.Event(), threading.Barrier(3)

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
    assert f"`{shop.name('a')}` ({LIMITS}, at least 2 seen checked out at once)" in shop.only()["sentence"]


def test_an_async_queue_pool_that_times_out_is_reported(tmp_path: pathlib.Path):
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    options: dict[str, Any] = {"poolclass": sa.pool.AsyncAdaptedQueuePool, "pool_size": 1, "max_overflow": 0}
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}", pool_timeout=0.05, **options)
    shop = Shop(tmp_path)
    shop.context.capture.engine_registry.add(engine)
    store = shop.context.capture.exceptions

    async def exhaust() -> None:
        async with engine.connect():
            try:
                await engine.connect()
            except sa.exc.TimeoutError as exc:
                store.record(exc, "log", None, "main")
        await engine.dispose()

    asyncio.run(exhaust())
    assert (
        "(limited to 1 connection, pool timeout 50 ms, at least 1 seen checked out at once)" in shop.only()["sentence"]
    )


def test_pools_past_the_remembered_ones_are_said_to_be_left_out(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a", "gone", registered=("a",))
    shop.time_out("gone")
    shop.collect("gone")
    before = shop.only()["sentence"]
    for _ in range(80):
        shop.engine("passing", pool_size=1).raw_connection().close()
    gc.collect()
    left_out = "Some other pools that no longer exist are not in this list."
    assert left_out not in before
    assert left_out in shop.only()["sentence"]


CAUSE = re.compile(
    r"\b(caus\w+|culprit|responsible|blam\w+|suspect\w*|likely|because of|exhausted|not excluded)\b", re.IGNORECASE
)


@pytest.mark.parametrize("names", [("a",), ("a", "b")], ids=["one-pool", "two-pools"])
def test_no_field_or_text_names_a_cause(tmp_path: pathlib.Path, names: tuple[str, ...]):
    shop = Shop(tmp_path, *names)
    for name in names:
        shop.use(name)
    shop.time_out("a")
    row = shop.only()
    text = json.dumps([row, insights_service(shop.context).insight(row["id"]), shop.reason()])
    assert CAUSE.findall(text) == []
    assert row["subject"] == SUBJECT
    assert "A listed pool did not necessarily time out" in " ".join(row["limitations"])


# --- without a timeout: what was recorded, or undecided ---


def test_a_wait_while_connects_fail_is_not_called_absent(tmp_path: pathlib.Path):
    """Two failing connects hold the free slots, and SQLAlchemy reports neither them nor the wait they cause."""
    shop = Shop(tmp_path)
    waited: list[float] = []

    def wait() -> None:
        began = time.perf_counter()
        shop.engines["slow"].raw_connection().close()
        waited.append(time.perf_counter() - began)

    connecting = Connecting(shop, "slow", pool_timeout=3)  # a failed connect wakes no waiter: it waits all of this
    with connecting:
        waiter = threading.Thread(target=wait)
        waiter.start()
        waiter.join(0.2)
        connecting.answer.set()
        waiter.join(20)
    assert waited[0] > 0.1
    assert shop.reason().endswith(f". {CLEAN}")


def test_a_pool_not_seen_full_is_reported_with_what_was_recorded(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    assert [shop.client.get("/use/a").status_code for _ in range(3)] == [200] * 3
    assert shop.findings() == []
    assert shop.reason().endswith(f". {CLEAN}")


def test_a_clean_pool_still_reads_as_clean_after_its_engine_was_disposed(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    for _ in range(3):
        shop.use("a")
        shop.engines["a"].dispose()
        gc.collect()
    assert shop.reason().endswith(f". {CLEAN}")


def test_healthy_pools_that_are_gone_leave_no_record_and_no_doubt(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.use("a")
    for _ in range(80):
        shop.engine("passing").raw_connection().close()
    gc.collect()
    assert CLEAN in shop.reason()
    assert "undecided" not in shop.reason()


@pytest.mark.parametrize("pool_timeout", [None, float("inf")])
def test_a_pool_without_a_timeout_does_not_fail_the_report(tmp_path: pathlib.Path, pool_timeout: float | None):
    shop = Shop(tmp_path)
    shop.register("a", shop.engine("a", pool_timeout=pool_timeout))
    shop.client.get("/use/a")
    answer = shop.client.get("/sharpit/api/runtime-insights")
    assert answer.status_code == 200
    check = next(c for c in answer.json()["checks"] if c["kind"] == "pool-demand")
    assert check["reason"].endswith(f". {CLEAN}")


def test_a_wait_at_a_pool_that_was_then_replaced_is_unknown(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    shop.register("a", shop.engine("a", pool_timeout=20))
    shop.make_wait("a")
    shop.engines["a"].dispose()
    shop.use("a")
    assert "1 data source is undecided: a pool was full at least once" in shop.reason()


def test_a_wait_at_a_pool_whose_record_is_lost_is_unknown(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.fill("a")
    shop.engines["a"].dispose()
    for _ in range(80):
        shop.engine("passing", pool_size=1).raw_connection().close()
    gc.collect()
    shop.use("a")
    assert "1 data source is undecided: the record of a pool that no longer exists was given up" in shop.reason()


def test_a_failed_connect_leaves_the_waits_unknown(tmp_path: pathlib.Path):
    shop = Shop(tmp_path)
    shop.register("a", sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'a.db'}", pool_size=2))
    with pytest.raises(sa.exc.OperationalError):
        shop.engines["a"].connect()
    (tmp_path / "missing").mkdir()
    shop.use("a")
    assert "1 data source is undecided: a connect failed" in shop.reason()


def test_a_pool_that_was_full_when_the_capture_began_is_not_called_free_of_waits(tmp_path: pathlib.Path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}", pool_size=2, max_overflow=0, pool_timeout=20)
    held = [engine.connect(), engine.connect()]  # taken unseen
    waiter = threading.Thread(target=lambda: engine.connect().close())
    waiter.start()
    shop = Shop(tmp_path)
    shop.register("p", engine)
    waiter.join(0.1)
    for conn in held:
        conn.close()
    waiter.join(20)
    assert "1 data source is undecided: a pool was full at least once" in shop.reason()


def test_pools_that_cannot_be_read_leave_their_waits_unknown(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    def unreadable(_ctx: object) -> None:
        raise RuntimeError("pool")

    shop = Shop(tmp_path, "a")
    shop.use("a")
    monkeypatch.setattr(leases, "pool_facts", unreadable)
    assert "1 data source is undecided: its pool is not known; the pools could not be read" in shop.reason()


def test_a_handled_timeout_leaves_the_answer_unknown_not_clean(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    assert shop.client.get("/handled/a").status_code == 503
    assert shop.findings() == []
    assert "1 data source is undecided: a pool was full at least once" in shop.reason()


def test_reading_the_report_takes_no_connection(tmp_path: pathlib.Path):
    shop = Shop(tmp_path, "a")
    shop.fill("a")
    pool, journal = shop.engines["a"].pool, shop.context.capture.journal
    before = (pool.checkedin(), pool.checkedout(), len(journal.records("connection")))
    shop.reason()
    after = (pool.checkedin(), pool.checkedout(), len(journal.records("connection")))
    assert before == (2, 0, 2)
    assert after == before
