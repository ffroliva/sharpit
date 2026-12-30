"""Open connection leases and pool marks (BootUI ``OpenConnectionLease``, ``openConnectionsSnapshot``)."""

from __future__ import annotations

import asyncio
import gc
import threading
import warnings
import weakref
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
    facts = [known for known in leases.pool_facts(handle.context).known if known.current]
    assert len(facts) == 1
    return facts[0]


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
    assert _facts(pooled).most == 2


def test_a_connection_collected_without_close_is_counted_as_leaked(pooled: Any):
    conn = pooled.engine.connect()
    assert len(_open(pooled).leases) == 1
    del conn
    gc.collect()
    opened = _open(pooled)
    assert opened.leases == ()
    assert opened.leaked == {_facts(pooled).data_source: 1}


def test_a_leak_names_its_pool_once_also_while_the_pool_is_being_collected(pooled: Any):
    """A pool that is collected during the read is among the live pools and among those that are gone."""
    conn = pooled.engine.connect()
    del conn
    gc.collect()
    marks = leases.marks_of(pooled.engine.pool)
    leases._leaks.append(marks)  # pyright: ignore[reportPrivateUsage]
    assert _open(pooled).leaks == (leases.Leak(_facts(pooled).data_source, marks.number, 1),)


def test_the_leak_of_an_engine_that_is_not_registered_belongs_to_no_data_source(pooled: Any, tmp_path: Path):
    other = sa.create_engine(f"sqlite:///{tmp_path / 'other.db'}")
    conn = other.raw_connection()  # fires no engine event, so nothing registers the engine
    del conn
    gc.collect()
    assert leases.marks_of(other.pool).leaked == 1
    assert _open(pooled).leaks == ()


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
    assert facts.may_have_waited is True


def test_a_detached_connection_ends_its_lease_and_is_marked(pooled: Any):
    conn = pooled.engine.connect()
    held = len(_open(pooled).leases)
    conn.detach()
    opened, facts = _open(pooled), _facts(pooled)
    conn.close()
    assert (held, opened.leases) == (1, ())
    assert opened.leaked == {}
    assert facts.doubts == (leases.DETACHED,)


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
    assert _facts(pooled).may_have_waited is True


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
    assert facts.may_have_waited is True


def test_two_engines_over_one_pool_are_one_data_source(pooled: Any):
    """``execution_options()`` returns a second engine that shares the pool."""
    registry = pooled.context.capture.engine_registry
    second = pooled.engine.execution_options(isolation_level="AUTOCOMMIT")  # kept: the registry holds it weakly
    registry.add(second)
    assert len(registry.names()) == 2
    assert _facts(pooled).data_source == registry.name_of_pool(pooled.engine.pool)


def test_a_pool_whose_engine_is_not_registered_is_known_without_a_name(pooled: Any, tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'other.db'}"
    other = sa.create_engine(url, pool_size=2, max_overflow=0, pool_timeout=5)
    other.raw_connection().close()  # fires no engine event, so nothing registers the engine
    known = [facts for facts in leases.pool_facts(pooled.context).known if not facts.current]
    assert [(f.data_source, f.maximum, f.timeout_ms, f.most) for f in known] == [(None, 2, 5_000, 1)]


def test_the_record_of_a_pool_that_is_gone_is_bounded_and_keeps_nothing_alive(pooled: Any):
    pools: list[weakref.ref[Any]] = []
    for _ in range(80):
        engine = sa.create_engine("sqlite://", poolclass=sa.pool.QueuePool, pool_size=1, max_overflow=0)
        engine.raw_connection().close()
        pools.append(weakref.ref(engine.pool))
        del engine
    gc.collect()
    found = leases.pool_facts(pooled.context)
    assert [pool() for pool in pools] == [None] * 80
    assert len([facts for facts in found.known if not facts.current]) == 64
    assert (found.left_out, found.gaps) == (True, (leases.RECORD_LOST,))


def test_a_pool_that_is_gone_and_made_nobody_wait_leaves_no_record(pooled: Any):
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.QueuePool, pool_size=2)
    engine.raw_connection().close()
    before = leases.pool_facts(pooled.context)
    del engine
    gc.collect()
    found = leases.pool_facts(pooled.context)
    assert (len(before.known), before.left_out) == (2, False)
    assert (len(found.known), found.left_out, found.gaps) == (1, True, ())


def test_a_pool_first_used_under_the_capture_is_followed_from_its_start(pooled: Any):
    with pooled.engine.connect():
        pass
    assert _facts(pooled).may_have_waited is False


def test_a_pool_that_opened_every_connection_before_the_capture_is_not_followed_from_its_start(tmp_path: Path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'early.db'}", pool_size=2, max_overflow=3)
    with engine.connect(), engine.connect():
        pass
    facts = _facts(_handle(engine))
    assert facts.most < facts.maximum
    assert facts.doubts == (leases.SEEN_LATE,)


def test_a_pool_of_size_one_with_overflow_registered_at_install_has_no_late_doubt(tmp_path: Path):
    from fastapi.testclient import TestClient

    first = sa.create_engine(f"sqlite:///{tmp_path / 'one.db'}", pool_size=1, max_overflow=10)
    app = FastAPI()

    @app.get("/q")
    def query() -> dict[str, bool]:
        with first.connect() as conn:
            conn.exec_driver_sql("select 1")
        return {"ok": True}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[first],
        runtime_journal_sources=("http", "sql", "connection"),
    )
    second = sa.create_engine(f"sqlite:///{tmp_path / 'two.db'}", pool_size=1, max_overflow=10)
    other = _handle(second)
    try:
        assert TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)).get("/q").status_code == 200
        with second.connect():
            pass
        facts, other_facts = _facts(handle), _facts(other)
        assert (facts.maximum, facts.most, facts.doubts) == (11, 1, ())
        assert (other_facts.maximum, other_facts.most, other_facts.doubts) == (11, 1, ())
    finally:
        first.dispose()
        second.dispose()


def test_a_pool_of_size_one_used_before_install_keeps_the_late_doubt(tmp_path: Path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'used.db'}", pool_size=1, max_overflow=10)
    try:
        with engine.connect():
            pass
        handle = _handle(engine)
        with engine.connect():
            pass
        facts = _facts(handle)
        assert facts.most < facts.maximum
        assert facts.doubts == (leases.SEEN_LATE,)
    finally:
        engine.dispose()


@pytest.mark.parametrize("how", ["discovered", "after_use"])
def test_a_pool_of_size_one_registered_late_keeps_the_late_doubt(tmp_path: Path, how: str):
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        runtime_journal_sources=("connection",),
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / f'{how}.db'}", pool_size=1, max_overflow=10)
    try:
        if how == "discovered":
            with engine.connect():
                pass
        else:
            engine.raw_connection().close()
            handle.context.capture.engine_registry.add(engine)
        facts = _facts(handle)
        assert facts.most < facts.maximum
        assert facts.doubts == (leases.SEEN_LATE,)
    finally:
        engine.dispose()


def test_a_sample_does_not_take_the_lock_of_the_pool(pooled: Any, monkeypatch: pytest.MonkeyPatch):
    """``checkedout()`` takes the lock every caller of the pool shares."""
    counted: list[int] = []
    monkeypatch.setattr(pooled.engine.pool, "checkedout", lambda: counted.append(1) or 0)
    with pooled.engine.connect(), pooled.engine.connect():
        pass
    assert _facts(pooled).most == 2
    assert counted == []


@pytest.mark.parametrize("held", range(1, 6))
def test_the_most_connections_checked_out_at_once_is_what_the_pool_had_out(tmp_path: Path, held: int):
    """Three connections are kept and two overflow ones closed on release: the number does not go down with them."""
    handle = _handle(sa.create_engine(f"sqlite:///{tmp_path / 'o.db'}", pool_size=3, max_overflow=2))
    taken = [handle.engine.connect() for _ in range(held)]
    out = handle.engine.pool.checkedout()
    for conn in taken:
        conn.close()
    for _ in range(4):
        handle.engine.connect().close()
    facts = _facts(handle)
    assert (out, facts.most) == (held, held)
    assert facts.may_have_waited is (held == 5)


def test_a_slot_whose_connection_is_still_being_opened_counts(pooled: Any):
    """A release seen meanwhile finds the pool full, though only one ``checkout`` event has fired."""
    opening, resume = threading.Event(), threading.Event()
    first = pooled.engine.connect()

    def slowly(*_: object) -> None:
        opening.set()
        assert resume.wait(10)

    sa.event.listen(pooled.engine, "do_connect", slowly)
    other = threading.Thread(target=lambda: pooled.engine.connect().close())
    other.start()
    assert opening.wait(10)
    first.close()
    marks = leases.marks_of(pooled.engine.pool)
    most = marks.most
    resume.set()
    other.join(10)
    assert most == 2


def test_a_gap_in_the_events_leaves_the_pools_and_the_window_unproven(pooled: Any):
    with pooled.engine.connect():
        pass
    before = (_facts(pooled).may_have_waited, leases.pool_facts(pooled.context).gaps)
    sqla.remove(pooled.context)
    sqla.add(pooled.context, statements=True, discovery=True)
    assert before == (False, ())
    assert _facts(pooled).doubts == (leases.UNSEEN,)
    assert leases.pool_facts(pooled.context).gaps == (leases.SUSPENDED,)


def test_a_context_suspended_while_another_one_listens_has_a_gap_of_its_own(pooled: Any, tmp_path: Path):
    other = _handle(sa.create_engine(f"sqlite:///{tmp_path / 'other.db'}"))
    sqla.remove(pooled.context)
    sqla.add(pooled.context, statements=True, discovery=True)
    assert leases.pool_facts(pooled.context).gaps != ()
    assert leases.pool_facts(other.context).gaps == ()


def test_a_failed_connect_is_marked_for_sharpits_own_attempt_too(tmp_path: Path):
    handle = _handle(sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}"))
    before = _facts(handle).may_have_waited
    with internal(), pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    assert (before, _facts(handle).may_have_waited) == (False, True)


@pytest.mark.parametrize(
    ("options", "waits", "maximum", "timeout_ms"),
    [
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": 1, "pool_timeout": 2}, False, 4, 2000),
        ({"poolclass": sa.pool.QueuePool, "pool_size": 3, "max_overflow": -1}, False, None, None),
        ({"poolclass": sa.pool.NullPool}, False, None, None),
        ({"poolclass": sa.pool.StaticPool}, False, None, None),
        ({"poolclass": sa.pool.SingletonThreadPool}, False, None, None),
        ({"poolclass": type("Custom", (sa.pool.NullPool.__base__,), {})}, True, None, None),
    ],
    ids=["queue", "unbounded", "null", "static", "singleton", "custom"],
)
def test_a_new_pool_made_nobody_wait_unless_its_class_is_not_known(
    options: dict[str, Any], waits: bool, maximum: int | None, timeout_ms: int | None
):
    facts = _facts(_handle(sa.create_engine("sqlite://", **options)))
    assert facts.may_have_waited is waits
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
