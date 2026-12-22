"""Open connection leases and pool marks (BootUI ``OpenConnectionLease``, ``openConnectionsSnapshot``)."""

from __future__ import annotations

import asyncio
import gc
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
def clean_listeners() -> Iterator[None]:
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
    facts = leases.pool_facts(handle.context)
    assert len(facts) == 1
    return next(iter(facts.values()))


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
    assert _facts(pooled).full_ns > 0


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
    assert facts.detached_ns > 0


def test_a_detached_connection_ends_its_lease_and_is_marked(pooled: Any):
    conn = pooled.engine.connect()
    held = len(_open(pooled).leases)
    conn.detach()
    opened, facts = _open(pooled), _facts(pooled)
    conn.close()
    assert (held, opened.leases) == (1, ())
    assert opened.leaked == {}
    assert facts.detached_ns > 0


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


def test_a_pool_is_marked_full_only_when_every_slot_was_taken(pooled: Any):
    with pooled.engine.connect():
        pass
    before = _facts(pooled)
    with pooled.engine.connect(), pooled.engine.connect():
        during = _facts(pooled)
    after = _facts(pooled)
    assert (before.maximum, before.full_ns) == (2, 0)
    assert (during.active, during.full_ns > 0) == (2, True)
    assert after.full_ns > before.since_ns


def test_the_last_slot_released_marks_the_end_of_the_full_interval(pooled: Any):
    first, second = pooled.engine.connect(), pooled.engine.connect()
    obtained = [lease.obtained_ns for lease in _open(pooled).leases]
    first.close()
    second.close()
    assert len(obtained) == 2
    assert _facts(pooled).full_ns > max(obtained)


def test_a_full_pool_is_marked_at_the_checkout_that_filled_it(tmp_path: Path):
    """The release that ends this full interval is not followed: its connection was taken before the capture began."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'early.db'}", pool_size=2, max_overflow=0)
    early = engine.connect()
    handle = _handle(engine)
    with internal(), engine.connect():
        early.close()
        left = engine.pool.checkedout()
    assert left == 1
    assert _facts(handle).full_ns > 0


def test_a_pool_timeout_leaves_the_pool_marked_full(pooled: Any):
    with pooled.engine.connect(), pooled.engine.connect(), pytest.raises(sa.exc.TimeoutError):
        pooled.engine.connect()
    assert _facts(pooled).full_ns > 0


def test_events_are_followed_from_the_last_time_the_capture_was_attached(pooled: Any):
    with pooled.engine.connect():
        pass
    first = _facts(pooled).since_ns
    assert _facts(pooled).since_ns == first
    sqla.remove(pooled.context)
    sqla.add(pooled.context, statements=True, discovery=True)
    assert _facts(pooled).since_ns > first


def test_a_failed_connect_is_marked_for_sharpits_own_attempt_too(tmp_path: Path):
    handle = _handle(sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}"))
    with internal(), pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    assert _facts(handle).failed_ns > 0


@pytest.mark.parametrize(
    ("options", "queues", "maximum", "timeout_ms"),
    [
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": 1, "pool_timeout": 2}, True, 4, 2000),
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": -1}, False, None, None),
        ({"poolclass": sa.pool.NullPool}, False, None, None),
        ({"poolclass": sa.pool.StaticPool}, False, None, None),
        ({"poolclass": sa.pool.SingletonThreadPool}, False, None, None),
        ({"poolclass": type("Custom", (sa.pool.NullPool.__base__,), {})}, None, None, None),
    ],
    ids=["queue", "unbounded", "null", "static", "singleton", "custom"],
)
def test_only_a_bounded_queue_pool_can_make_a_caller_wait(
    options: dict[str, Any], queues: bool | None, maximum: int | None, timeout_ms: int | None
):
    facts = _facts(_handle(sa.create_engine("sqlite://", **options)))
    assert facts.queues is queues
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
    ],
    ids=["file", "localhost", "ipv4", "ipv6", "socket", "query-host", "remote", "not-an-address"],
)
def test_a_database_on_this_machine_is_told_apart(url: str, local: bool):
    assert leases._is_local(sa.engine.make_url(url)) is local  # pyright: ignore[reportPrivateUsage]
