"""Open connection leases and pool marks (BootUI ``OpenConnectionLease``, ``openConnectionsSnapshot``)."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo, internal  # noqa: E402
from sharpit.engine.sqla import leases  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy


@pytest.fixture(autouse=True)
def clean_listeners(no_earlier_pools: None) -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _handle(engine: Any) -> Any:
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=("connection",),
    )
    handle.engine = engine
    return handle


@pytest.fixture
def pooled(tmp_path: Path) -> Iterator[Any]:
    """An install over a queue pool of two connections and no overflow."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'pool.db'}", pool_size=2, max_overflow=0, pool_timeout=0.05)
    yield _handle(engine)
    engine.dispose()


def _facts(handle: Any) -> Any:
    facts = leases.pool_facts(handle.context).named
    assert len(facts) == 1
    return next(iter(facts.values()))


def _last(facts: Any, reason: str) -> int:
    """When ``reason`` last left open whether a caller waited; 0: never."""
    return 0 if facts.doubt is None else facts.doubt.reasons.get(reason, 0)


def second_was_given(record: Any, handle: Any) -> bool:
    """The pool holds only the detached record, so the second caller was given that one."""
    return handle.engine.pool.checkedin() == 1 and record.dbapi_connection is not None


def _open(handle: Any) -> Any:
    return leases.open_connections(handle.context)


# ported: ConnectionFailureCaptureTests.tracksOpenConnectionsUntilReleasedWithoutInflatingHeldConnectionCountsInAggregates  # noqa: E501
def test_a_held_connection_is_an_open_lease_of_its_request(pooled: Any):
    token = REQUEST.set(RequestInfo("0123456789abcdef", pooled.context.context_id, "GET", "/x", None, 0, None))
    try:
        with pooled.engine.connect():
            opened = _open(pooled)
    finally:
        REQUEST.reset(token)
    name = _facts(pooled).data_source
    assert [(lease.data_source, lease.request_id) for lease in opened.leases] == [(name, "0123456789abcdef")]
    assert 0 < opened.leases[0].obtained_ns <= opened.at_ns
    assert opened.overflowed is False


def test_a_released_connection_is_no_longer_open(pooled: Any):
    with pooled.engine.connect():
        held = len(_open(pooled).leases)
    assert (held, len(_open(pooled).leases)) == (1, 0)


def test_sharpits_own_connection_is_not_a_lease_but_takes_a_slot(pooled: Any):
    with internal(), pooled.engine.connect(), pooled.engine.connect():
        opened = _open(pooled)
    assert opened.leases == ()
    assert _last(_facts(pooled), "was-full") > 0


def test_a_connection_collected_without_close_is_counted_as_leaked(pooled: Any):
    conn = pooled.engine.connect()
    assert len(_open(pooled).leases) == 1
    del conn
    gc.collect()
    opened = _open(pooled)
    assert opened.leases == ()
    assert opened.leaked == {_facts(pooled).data_source: 1}


def test_a_closed_connection_is_not_counted_as_leaked(pooled: Any):
    conn = pooled.engine.connect()
    during = len(_open(pooled).leases)
    conn.close()
    del conn
    gc.collect()
    assert (during, _open(pooled).leaked) == (1, {})


def test_an_async_connection_collected_without_close_is_counted_as_leaked(tmp_path: Path):
    """The pool cannot reset it outside the event loop: it detaches it, and no ``checkin`` fires."""
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    async def leak() -> tuple[int, Any, Any]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
        handle = _handle(engine)
        conn = await engine.connect()
        held = len(_open(handle).leases)
        driver = (await conn.get_raw_connection()).driver_connection
        del conn
        gc.collect()
        found = (held, _open(handle), _facts(handle))
        if hasattr(driver, "stop"):  # ends the driver's thread; ``close`` would wait for ever on a stopped one
            driver.stop()
        else:  # aiosqlite before 0.22, which the pool leaves running
            await driver.close()
        await engine.dispose()
        return found

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sa.exc.SAWarning)
        held, opened, facts = asyncio.run(leak())
    assert held == 1
    assert opened.leases == ()
    assert opened.leaked == {facts.data_source: 1}
    assert _last(facts, "detached") > 0


def test_a_detached_connection_ends_its_lease_and_is_marked(pooled: Any):
    conn = pooled.engine.connect()
    held = len(_open(pooled).leases)
    conn.detach()
    opened, facts = _open(pooled), _facts(pooled)
    conn.close()
    assert (held, opened.leases) == (1, ())
    assert opened.leaked == {}
    assert _last(facts, "detached") > 0


def test_leases_past_the_cap_make_the_list_incomplete_until_they_end(pooled: Any, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(leases, "MAX_TRACKED", 1)
    with pooled.engine.connect():
        with pooled.engine.connect():
            over = _open(pooled)
        after = _open(pooled)
    assert (len(over.leases), over.overflowed) == (1, True)
    assert (len(after.leases), after.overflowed) == (1, False)


def test_a_lease_is_not_open_once_no_listener_can_see_its_release(pooled: Any):
    with pooled.engine.connect():
        held = len(_open(pooled).leases)
        sqla.remove(pooled.context)
        gone = len(_open(pooled).leases)
    assert (held, gone) == (1, 0)


def test_a_connection_closed_while_the_listener_was_off_is_dropped_from_the_list(pooled: Any):
    conn = pooled.engine.connect()
    held = len(_open(pooled).leases)
    pool = sa.pool.Pool
    sa.event.remove(pool, "checkin", sqla.connections.checkin)
    try:
        conn.close()
    finally:
        sa.event.listen(pool, "checkin", sqla.connections.checkin)
    assert (held, len(_open(pooled).leases)) == (1, 0)


def test_a_record_taken_again_during_a_detach_keeps_its_new_lease(pooled: Any):
    """``detach()`` returns the record to the pool before the event fires, so another caller can already hold it."""
    taken: list[Any] = []

    def other_caller(_connection: Any, record: Any) -> None:
        taken.append((pooled.engine.connect(), record))

    first = pooled.engine.connect()
    sa.event.listen(sa.pool.Pool, "detach", other_caller, insert=True)
    try:
        first.detach()
    finally:
        sa.event.remove(sa.pool.Pool, "detach", other_caller)
    second, record = taken[0]
    opened = _open(pooled)
    first.close()
    second.close()
    assert second_was_given(record, pooled)
    assert len(opened.leases) == 1
    assert len(pooled.context.capture.journal.records("connection")) == 1  # the release of the second is not lost
    assert _open(pooled).leases == ()
    assert _last(_facts(pooled), "detached") > 0


def test_a_detach_is_marked_while_its_record_reconnects_for_another_caller(pooled: Any):
    """The reconnect clears the record's ``info`` before the next ``checkout``: the event finds nothing there."""
    reached, resume = threading.Event(), threading.Event()
    first = pooled.engine.connect()

    def reconnecting(*_: object) -> None:
        reached.set()
        assert resume.wait(10)

    other = threading.Thread(target=lambda: pooled.engine.connect().close())

    def start_other_caller(*_: object) -> None:
        other.start()
        assert reached.wait(10)

    sa.event.listen(pooled.engine, "do_connect", reconnecting)
    sa.event.listen(sa.pool.Pool, "detach", start_other_caller, insert=True)
    try:
        first.detach()
        opened, facts = _open(pooled), _facts(pooled)
    finally:
        resume.set()
        other.join(10)
        sa.event.remove(sa.pool.Pool, "detach", start_other_caller)
        first.close()
    assert opened.leases == ()
    assert _last(facts, "detached") > 0


def test_two_engines_over_one_pool_are_one_data_source(pooled: Any):
    """``execution_options()`` returns a second engine that shares the pool."""
    registry = pooled.context.capture.engine_registry
    second = pooled.engine.execution_options(isolation_level="AUTOCOMMIT")  # kept: the registry holds it weakly
    registry.add(second)
    assert len(registry.names()) == 2
    assert list(leases.pool_facts(pooled.context).named) == [registry.name_of_pool(pooled.engine.pool)]


def test_a_full_pool_whose_engine_is_not_registered_is_known_to_have_been_able_to_time_out(pooled: Any, tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'other.db'}"
    other = sa.create_engine(url, pool_size=2, max_overflow=0, pool_timeout=5)
    other.raw_connection().close()  # fires no engine event, so nothing registers the engine
    with_a_free_slot = leases.pool_facts(pooled.context)
    first, second = other.raw_connection(), other.raw_connection()
    now_ms = time.time_ns() // 1_000_000
    full = leases.pool_facts(pooled.context)
    first.close()
    second.close()
    assert [facts.doubt for facts in with_a_free_slot.others] == [None]
    assert [(facts.data_source, facts.timeout_ms) for facts in full.others] == [(None, 5_000)]
    assert abs(full.others[0].doubt.until_ms - now_ms) < 60_000
    assert len(full.named) == 1


def test_an_unregistered_pool_that_cannot_time_out_is_not_reported(pooled: Any):
    other = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    other.raw_connection().close()
    endless = sa.create_engine("sqlite://", poolclass=sa.pool.QueuePool, pool_size=1, max_overflow=0, pool_timeout=None)
    endless.raw_connection().close()
    assert [facts.timeout_ms for facts in leases.pool_facts(pooled.context).others] == [None, None]


def test_a_pool_first_used_under_the_capture_is_followed_from_its_start(pooled: Any):
    with pooled.engine.connect():
        pass
    assert _last(_facts(pooled), "not-followed") == 0


def test_a_pool_that_opened_every_connection_before_the_capture_is_followed_only_from_then(tmp_path: Path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'early.db'}", pool_size=2, max_overflow=0)
    with engine.connect(), engine.connect():
        pass
    handle = _handle(engine)
    with engine.connect():
        pass
    assert _last(_facts(handle), "not-followed") > 0


def test_a_pool_that_has_not_opened_every_connection_is_judged_without_its_queue(
    pooled: Any, monkeypatch: pytest.MonkeyPatch
):
    """``checkedout()`` takes the lock every caller of the pool shares."""
    counted: list[int] = []
    checkedout = pooled.engine.pool.checkedout
    monkeypatch.setattr(pooled.engine.pool, "checkedout", lambda: counted.append(checkedout()) or counted[-1])
    with pooled.engine.connect():
        pass
    with_a_free_slot = len(counted)
    with pooled.engine.connect(), pooled.engine.connect():
        pass
    assert with_a_free_slot == 0
    assert max(counted) == 2


def test_a_pool_is_marked_full_only_when_every_slot_was_taken(pooled: Any):
    with pooled.engine.connect():
        pass
    before = _facts(pooled)
    with pooled.engine.connect(), pooled.engine.connect():
        during = _facts(pooled)
    after = _facts(pooled)
    assert (before.maximum, _last(before, "was-full")) == (2, 0)
    assert _last(during, "was-full") > 0
    assert _last(after, "was-full") > _last(before, "not-followed")


def test_the_last_slot_released_marks_the_end_of_the_full_interval(pooled: Any):
    first, second = pooled.engine.connect(), pooled.engine.connect()
    obtained = [lease.obtained_ns for lease in _open(pooled).leases]
    first.close()
    second.close()
    assert len(obtained) == 2
    assert _last(_facts(pooled), "was-full") > max(obtained)


def test_a_full_pool_is_marked_at_the_checkout_that_filled_it(tmp_path: Path):
    """The release that ends this full interval is not followed: its connection was taken before the capture began."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'early.db'}", pool_size=2, max_overflow=0)
    early = engine.connect()
    handle = _handle(engine)
    with internal(), engine.connect():
        early.close()
        left = engine.pool.checkedout()
    assert left == 1
    assert _last(_facts(handle), "was-full") > 0


def test_a_pool_timeout_leaves_the_pool_marked_full(pooled: Any):
    with pooled.engine.connect(), pooled.engine.connect(), pytest.raises(sa.exc.TimeoutError):
        pooled.engine.connect()
    assert _last(_facts(pooled), "was-full") > 0


def test_events_are_followed_from_the_last_time_the_capture_was_attached(pooled: Any):
    with pooled.engine.connect():
        pass
    first = _last(_facts(pooled), "not-followed")
    assert _last(_facts(pooled), "not-followed") == first
    sqla.remove(pooled.context)
    sqla.add(pooled.context, statements=True, discovery=True)
    assert _last(_facts(pooled), "not-followed") > first


def test_a_failed_connect_is_marked_for_sharpits_own_attempt_too(tmp_path: Path):
    handle = _handle(sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}"))
    with internal(), pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    assert _last(_facts(handle), "connect-failed") > 0


@pytest.mark.parametrize(
    ("options", "known", "maximum", "timeout_ms"),
    [
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": 1, "pool_timeout": 2}, True, 4, 2000),
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": -1}, True, None, None),
        ({"poolclass": sa.pool.NullPool}, True, None, None),
        ({"poolclass": sa.pool.StaticPool}, True, None, None),
        ({"poolclass": sa.pool.SingletonThreadPool}, True, None, None),
        ({"poolclass": type("Custom", (sa.pool.NullPool.__base__,), {})}, False, None, None),
    ],
    ids=["queue", "unbounded", "null", "static", "singleton", "custom"],
)
def test_only_a_bounded_queue_pool_can_make_a_caller_wait(
    options: dict[str, Any], known: bool, maximum: int | None, timeout_ms: int | None
):
    facts = _facts(_handle(sa.create_engine("sqlite://", **options)))
    assert (_last(facts, "unknown-pool") == 0) is known
    assert (facts.maximum, facts.timeout_ms) == (maximum, timeout_ms)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("sqlite://", True),
        ("postgresql+psycopg://u:p@localhost/db", True),
        ("postgresql+psycopg://u:p@127.0.0.1:5432/db", True),
        ("postgresql+psycopg://u:p@[::1]/db", True),
        ("postgresql+psycopg:///db?host=/var/run/postgresql", True),
        ("postgresql+psycopg:///db?host=db.example.org", False),
        ("postgresql+psycopg://u:p@db.example.org/db", False),
        ("postgresql+psycopg://u:p@127a.example.org/db", False),
        ("mssql+pyodbc:///?odbc_connect=Driver%3DODBC%3BServer%3Ddb.example.org", False),
        ("postgresql+psycopg:///db", False),
        ("mysql+pymysql://u:p@/db?unix_socket=/run/mysqld.sock", True),
        ("postgresql+psycopg://u:p@localhost/db?host=db.example.org", False),
    ],
    ids=[
        "file",
        "localhost",
        "ipv4",
        "ipv6",
        "socket",
        "query-host",
        "remote",
        "not-an-address",
        "odbc-string",
        "driver-default",
        "mysql-socket",
        "query-host-wins",
    ],  # fmt: skip
)
def test_a_database_on_this_machine_is_told_apart(url: str, local: bool):
    assert leases._is_local(sa.engine.make_url(url)) is local  # pyright: ignore[reportPrivateUsage]
