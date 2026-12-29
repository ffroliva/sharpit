"""The raw sqlite3 source (spec 0.3.0 §8.2-8.4, hardening rows A2-A7).

Every case is derived: BootUI wraps a JDBC ``DataSource``, so there is no BootUI oracle for a driver swap.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import types
import weakref
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from tests.pytest_plugin.inprocess import WithoutEarlier

from sharpit.engine import sqla
from sharpit.engine.capture.sqltrace import category_of
from sharpit.engine.sources import dispatch, sqlite
from sharpit.engine.sources.dispatch import SqlEvent
from sharpit.engine.sqltext import Dialect

HOLDER = "test"


class Sink:
    def __init__(self) -> None:
        self.events: list[SqlEvent] = []

    def on_sql(self, event: SqlEvent, test: tuple[str, int, str] | None) -> None:
        del test
        self.events.append(event)

    def on_exception(self, exc: BaseException, source: str, test: tuple[str, int, str] | None) -> None:
        del exc, source, test

    def on_escaped(self, exc: BaseException) -> None:
        del exc

    def register_app(self, app: object) -> None:
        del app


@pytest.fixture(autouse=True)
def _stdlib_restored() -> Iterator[None]:
    yield
    sqlite.detach_all(keep_scan=True)
    sqlite3.connect = sqlite3.dbapi2.connect  # a test that re-patched on purpose
    dispatch.set_session_sink(None)
    sqla.detach_session()


@pytest.fixture
def sink() -> Sink:
    sink = Sink()
    dispatch.set_session_sink(sink)
    return sink


@pytest.fixture
def conn(sink: Sink) -> Iterator[sqlite3.Connection]:
    assert sqlite.attach(HOLDER) is True
    connection = sqlite3.connect(":memory:")
    connection.execute("create table t (n integer)")
    sink.events.clear()
    yield connection
    connection.close()


def test_conn_execute_traced(conn: sqlite3.Connection, sink: Sink):
    conn.execute("insert into t values (?)", (5,))
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.source == "sqlite3"
    assert event.sql == "insert into t values (?)"
    assert event.parameters == (5,)
    assert event.rowcount == 1
    assert event.error is None
    assert event.connection_id == hex(id(conn))


def test_event_reads_as_sqlite(conn: sqlite3.Connection, sink: Sink):
    """sqlite's ``"..."`` is an identifier: an event read as MySQL would mask a column name as a string."""
    conn.execute('select "n" from t')
    assert [event.dialect for event in sink.events] == [Dialect.SQLITE]


def test_cursor_execute_traced(conn: sqlite3.Connection, sink: Sink):
    conn.cursor().execute("insert into t values (:n)", {"n": 6})
    assert [(e.source, e.sql, e.parameters) for e in sink.events] == [
        ("sqlite3", "insert into t values (:n)", {"n": 6})
    ]


def test_cursor_from_conn_execute_stays_traced(conn: sqlite3.Connection, sink: Sink):
    cur = conn.execute("insert into t values (1)")
    cur.execute("insert into t values (2)")
    assert [e.sql for e in sink.events] == ["insert into t values (1)", "insert into t values (2)"]


def test_executemany_one_event_batch_size(conn: sqlite3.Connection, sink: Sink):
    conn.executemany("insert into t values (?)", [(1,), (2,), (3,)])
    assert len(sink.events) == 1
    assert sink.events[0].executemany is True
    assert sink.events[0].batch_size == 3
    assert sink.events[0].rowcount == 3


def test_executescript_one_event_first_statement_category(conn: sqlite3.Connection, sink: Sink):
    script = "create table u (n integer); insert into u values (1);"
    conn.executescript(script)
    assert len(sink.events) == 1
    assert sink.events[0].sql == script
    assert category_of(sink.events[0].sql) == "DDL"
    assert sink.events[0].executemany is False


def test_executemany_generator_parameters(conn: sqlite3.Connection, sink: Sink):
    conn.executemany("insert into t values (?)", ((i,) for i in range(4)))
    assert conn.execute("select count(*) from t").fetchone() == (4,)
    assert sink.events[0].batch_size is None
    assert sink.events[0].executemany is True


def test_error_emitted_then_reraised_same_type(conn: sqlite3.Connection, sink: Sink):
    with pytest.raises(sqlite3.OperationalError, match="no such table") as caught:
        conn.execute("select * from missing")
    assert len(sink.events) == 1
    assert sink.events[0].error is caught.value
    assert sink.events[0].rowcount == -1


def test_caller_factory_subclass_traced(sink: Sink):
    class MyConnection(sqlite3.Connection):
        pass

    sqlite.attach(HOLDER)
    mine = sqlite3.connect(":memory:", factory=MyConnection)
    assert isinstance(mine, MyConnection)
    mine.execute("select 1")
    assert [e.sql for e in sink.events] == ["select 1"]
    mine.close()


def test_caller_factory_not_subclass_passed_through_with_limitation(sink: Sink):
    def factory(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return sqlite3.Connection(*args, **kwargs)

    sqlite.attach(HOLDER)
    plain = sqlite3.connect(":memory:", factory=factory)
    plain.execute("select 1")
    assert sink.events == []
    assert any("factory" in line for line in sqlite.limitations())
    plain.close()


def test_caller_cursor_class_traced(conn: sqlite3.Connection, sink: Sink):
    class MyCursor(sqlite3.Cursor):
        pass

    cur = conn.cursor(MyCursor)
    assert isinstance(cur, MyCursor)
    cur.execute("select 1")
    assert [e.sql for e in sink.events] == ["select 1"]


def test_never_uses_trace_callback(monkeypatch: pytest.MonkeyPatch, sink: Sink):
    """A4: ``set_trace_callback`` expands bound values the masker cannot see, so it is never called."""
    calls: list[object] = []
    monkeypatch.setattr(sqlite.TracedConnection, "set_trace_callback", lambda *a: calls.append(a), raising=False)
    sqlite.attach(HOLDER)
    traced = sqlite3.connect(":memory:")
    traced.execute("select ?", ("sk_live_" + "a" * 24,))
    assert len(sink.events) == 1
    assert calls == []
    traced.close()


def test_attach_idempotent_detach_own_only(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch):
    """A5: a second attach does nothing; detach restores only sharpit's own function."""
    assert sqlite.attach(HOLDER) is True
    patched = sqlite3.connect
    assert sqlite.attach(HOLDER) is False
    assert sqlite3.connect is patched

    def foreign(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return patched(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", foreign)
    with caplog.at_level(logging.WARNING, logger="sharpit"):
        assert sqlite.detach(HOLDER) is False
    assert sqlite3.connect is foreign
    assert len([r for r in caplog.records if "sqlite3.connect" in r.getMessage()]) == 1
    assert sqlite.is_attached() is False


def test_detach_restores_stdlib_when_last_holder_leaves():
    sqlite.attach(HOLDER)
    sqlite.attach("other")
    assert sqlite.detach(HOLDER) is False
    assert sqlite.is_attached() is True
    assert sqlite.detach("other") is True
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_inactive_attach_leaves_stdlib():
    """A2: nothing patched until something attaches."""
    assert sqlite3.connect is sqlite3.dbapi2.connect
    assert sqlite.is_attached() is False
    assert sqlite.detach(HOLDER) is False
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_cross_thread_still_raises_programming_error(sink: Sink):
    """A7: ``check_same_thread`` is untouched: the traced connection fails exactly like the stdlib one."""

    def use_from_thread(connection: sqlite3.Connection) -> str:
        found: list[str] = []

        def run() -> None:
            try:
                connection.execute("select 1")
            except sqlite3.ProgrammingError as exc:
                found.append(re.sub(r"\d+", "N", str(exc)))  # the thread ids differ

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        return found[0] if found else ""

    stdlib = sqlite3.dbapi2.connect(":memory:")
    expected = use_from_thread(stdlib)
    sqlite.attach(HOLDER)
    traced = sqlite3.connect(":memory:")
    assert expected.startswith("SQLite objects created in a thread")
    assert use_from_thread(traced) == expected
    stdlib.close()
    traced.close()
    assert sink.events == []


def test_sqlalchemy_sqlite_counted_once(sink: Sink):
    """Spec §8.3: SQLAlchemy opens SQLite through ``sqlite3.dbapi2.connect``, so it stays on its own source."""
    sa = pytest.importorskip("sqlalchemy")
    sqlite.attach(HOLDER)
    assert sqla.attach_session() is True
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        connection.execute(sa.text("select 1"))
    assert [e.source for e in sink.events] == ["sqlalchemy"]


def _false(_self: Dialect) -> bool:
    return False


# derived: Task 12 review: the listener chose by ``or``, so a falsy member read as UNSUPPORTED
def test_sqlalchemy_event_names_its_dialect_by_none_not_truth(monkeypatch: pytest.MonkeyPatch, sink: Sink):
    sa = pytest.importorskip("sqlalchemy")
    monkeypatch.setattr(Dialect, "__bool__", _false, raising=False)
    assert sqla.attach_session() is True
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        connection.execute(sa.text("select 1"))
    assert [e.dialect for e in sink.events] == [Dialect.SQLITE]


def test_sqlalchemy_aiosqlite_counted_once(sink: Sink):
    pytest.importorskip("aiosqlite")
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy.ext.asyncio import create_async_engine

    sqlite.attach(HOLDER)
    assert sqla.attach_session() is True

    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.connect() as connection:
            await connection.execute(sa.text("select 1"))
        await engine.dispose()

    asyncio.run(run())
    assert [e.source for e in sink.events] == ["sqlalchemy"]


def _module_named(name: str) -> Callable[[], sqlite3.Connection]:
    namespace: dict[str, Any] = {"__name__": name}
    exec("import sqlite3\ndef open_():\n    return sqlite3.connect(':memory:')\n", namespace)
    return namespace["open_"]


@pytest.mark.parametrize("caller", ["coverage.sqlitedb", "_pytest.cacheprovider", "aiosqlite.core"])
def test_coverage_and_pytest_connections_untraced(caller: str, sink: Sink):
    sqlite.attach(HOLDER)
    untraced = _module_named(caller)()
    untraced.execute("select 1")
    assert type(untraced) is sqlite3.Connection
    assert sink.events == []
    untraced.close()


def test_preexisting_connections_counted():
    sqlite.detach_all()
    early = sqlite3.dbapi2.connect(":memory:")
    sqlite.attach(HOLDER)
    assert sqlite.preexisting_connections() >= 1
    early.close()


def test_a_closed_connection_is_not_counted_as_opened_early():
    """It runs no statement any more. A failed commit of a disposed engine leaves one in the cycle of its traceback."""
    gc.collect()  # garbage from earlier tests must not leave between the two counts
    before = sqlite._count_preexisting()
    kept = [sqlite3.dbapi2.connect(":memory:") for _ in range(3)]
    kept[1].close()
    counted: list[int] = []
    # the connections belong to this thread, and an application installs sharpit from any
    counting = threading.Thread(target=lambda: counted.append(sqlite._count_preexisting() - before))
    counting.start()
    counting.join()
    try:
        assert counted == [2]
    finally:
        for connection in kept:
            connection.close()


def _never_initialized() -> sqlite3.Connection:
    """As one that another thread is opening: ``__init__`` has not finished."""
    return sqlite3.Connection.__new__(sqlite3.Connection)


def test_only_a_closed_connection_is_said_to_be_closed():
    """Pins the text of CPython: both states raise ``ProgrammingError``."""
    connection = sqlite3.dbapi2.connect(":memory:")
    assert sqlite._is_closed(connection) is False
    connection.close()
    assert sqlite._is_closed(connection) is True
    assert sqlite._is_closed(_never_initialized()) is False


def test_an_open_connection_with_a_negative_number_of_changes_is_not_said_to_be_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """``total_changes`` is a C int: after 2**31 changed rows (four minutes of work) an open connection answers this."""

    class Connection:
        total_changes = -2146967296

    module = types.SimpleNamespace(Connection=Connection, ProgrammingError=sqlite3.ProgrammingError)
    monkeypatch.setattr(sqlite, "sqlite3", module)
    assert sqlite._is_closed(Connection()) is False


def test_a_connection_that_another_thread_is_opening_is_counted():
    gc.collect()  # garbage from earlier tests must not leave between the two counts
    before = sqlite._count_preexisting()
    opening = _never_initialized()
    assert sqlite._count_preexisting() == before + 1
    del opening


def _scanned_count() -> int:
    """The count of a new scan, detached again: a second attach may use that scan."""
    count = _fresh_count()
    sqlite.detach(HOLDER)
    return count


def _count_of_the_next_attach() -> int:
    """As with request values on, where a pass of the runtime gate rests on the count."""
    sqlite.attach(HOLDER, exact=True)
    return sqlite.preexisting_connections()


@pytest.fixture
def no_leftovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan sees no connection of an earlier test. One that it leaves out (closed, or of an owner) makes every
    attach scan again: a test of that reuse then fails, and a test of what ends the reuse passes without its rule."""
    monkeypatch.setattr(sqlite, "gc", WithoutEarlier())


@pytest.mark.usefixtures("no_leftovers")
def test_an_open_connection_that_comes_while_a_closed_one_goes_is_counted():
    closed = sqlite3.dbapi2.connect(":memory:")
    closed.close()
    before = _scanned_count()
    del closed
    early = sqlite3.dbapi2.connect(":memory:")
    try:
        assert _count_of_the_next_attach() == before + 1
    finally:
        early.close()


@pytest.mark.usefixtures("no_leftovers")
@pytest.mark.parametrize("module", ["coverage.sqlitedb", "sqlalchemy.pool.base"])
def test_an_open_connection_that_comes_while_one_of_an_owner_goes_is_counted(module: str):
    owner = _owner_in(module)
    before = _scanned_count()
    owner.con.close()
    del owner
    early = sqlite3.dbapi2.connect(":memory:")
    try:
        assert _count_of_the_next_attach() == before + 1
    finally:
        early.close()


@pytest.mark.usefixtures("no_leftovers")
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("closed_before_the_scan", [True, False])
def test_a_closed_connection_that_is_opened_again_is_counted(closed_before_the_scan: bool, reset: bool):
    connection = sqlite3.dbapi2.connect(":memory:") if closed_before_the_scan else None
    if connection is not None:
        connection.close()
    before = _scanned_count()
    if connection is None:
        connection = sqlite3.dbapi2.connect(":memory:")
        connection.close()
    if reset:
        sqlite.detach_all(keep_scan=True)
    connection.__init__(":memory:")
    try:
        assert _count_of_the_next_attach() == before + 1
    finally:
        connection.close()


def test_a_connection_opened_while_the_memory_is_walked_is_traced(monkeypatch: pytest.MonkeyPatch, sink: Sink):
    """Another thread opens it after the walk has passed: neither the count nor a trace knew of it."""
    sqlite.detach_all()
    opened: list[sqlite3.Connection] = []
    real = gc.get_referrers

    def walk(*objs: object) -> list[Any]:
        found = real(*objs)
        if not opened:  # the first walk is the one that finds the connections
            opened.append(sqlite3.connect(":memory:"))
        return found

    monkeypatch.setattr(gc, "get_referrers", walk)
    sqlite.attach(HOLDER)
    monkeypatch.setattr(gc, "get_referrers", real)
    assert len(opened) == 1
    for connection in opened:
        connection.execute("select 1")
        connection.close()
    assert [event.sql for event in sink.events] == ["select 1"]


def test_an_attach_that_is_undone_while_the_memory_is_walked_leaves_nothing(monkeypatch: pytest.MonkeyPatch):
    calls = _scan_calls(monkeypatch)
    told: list[list[str]] = []
    real = gc.get_referrers

    def walk(*objs: object) -> list[Any]:
        if not told:
            told.append(sqlite.limitations())
            sqlite.detach(HOLDER)
        return real(*objs)

    monkeypatch.setattr(gc, "get_referrers", walk)
    sqlite.attach(HOLDER)
    monkeypatch.setattr(gc, "get_referrers", real)
    assert told == [[sqlite.COUNT_FAILED]]  # no count is known yet
    assert sqlite.is_attached() is False
    assert sqlite3.connect is sqlite3.dbapi2.connect
    sqlite.attach(HOLDER)
    assert len(calls) == 2


def _left_out(owned: bool) -> Any:
    """A holder of a connection that a scan sees and does not count: one of an owner, or a closed one."""
    if owned:
        return _owner_in("aiosqlite.core")
    closed = sqlite3.dbapi2.connect(":memory:")
    closed.close()
    return types.SimpleNamespace(con=closed)


@pytest.mark.usefixtures("no_leftovers")
@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize(("exact", "scans"), [(True, 3), (False, 1)])
def test_only_an_exact_attach_does_not_use_a_scan_again_that_left_a_connection_out(
    exact: bool, scans: int, owned: bool, monkeypatch: pytest.MonkeyPatch
):
    """The closed one can be opened again, and that of an owner can go while one of the application comes: neither
    changes the number of references. A walk for each attach is the price, which only the runtime gate needs."""
    calls = _scan_calls(monkeypatch)
    holder = _left_out(owned)
    for _ in range(3):
        sqlite.attach(HOLDER, exact=exact)
        sqlite.detach(HOLDER)
    holder.con.close()
    assert len(calls) == scans


def _come_unnoticed(holder: Any, owned: bool) -> sqlite3.Connection:
    """An open connection of the application comes, and the number of references stays as it is."""
    if owned:
        holder.con.close()
        del holder.con
        return sqlite3.dbapi2.connect(":memory:")
    holder.con.__init__(":memory:")
    return holder.con


@pytest.mark.usefixtures("no_leftovers")
@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("beside", [False, True])
def test_an_exact_attach_after_a_scan_was_used_again_counts_every_connection(beside: bool, owned: bool):
    """Also ``beside`` the holder that used the scan again and is still attached."""
    sqlite.detach_all()
    holder = _left_out(owned)
    sqlite.attach("other", exact=False)
    before = sqlite.preexisting_connections()
    sqlite.detach("other")
    early = _come_unnoticed(holder, owned)
    sqlite.attach("other", exact=False)
    not_noticed = sqlite.preexisting_connections(), sqlite.is_scan_used_again()
    if not beside:
        sqlite.detach("other")
    sqlite.attach(HOLDER)
    noticed = sqlite.preexisting_connections(), sqlite.is_scan_used_again()
    early.close()
    assert not_noticed == (before, True)
    assert noticed == (before + 1, False)


@pytest.mark.usefixtures("no_leftovers")
def test_an_exact_holder_beside_another_uses_the_scan_made_for_that_one(monkeypatch: pytest.MonkeyPatch):
    """It was made after the patch, so it is as exact as one of its own; and a holder attaches more than once."""
    calls = _scan_calls(monkeypatch)
    holder = _left_out(owned=False)
    sqlite.attach("other", exact=False)
    sqlite.attach(HOLDER)
    sqlite.attach(HOLDER)
    assert len(calls) == 1
    assert sqlite.is_scan_used_again() is False
    del holder


@pytest.mark.usefixtures("no_leftovers")
def test_the_count_is_a_gap_while_an_exact_holder_beside_another_has_it_made(monkeypatch: pytest.MonkeyPatch):
    sqlite.detach_all()
    holder = _left_out(owned=False)
    for _ in range(2):
        sqlite.detach("other")
        sqlite.attach("other", exact=False)
    told: list[list[str]] = []
    real = sqlite._scan

    def scan() -> tuple[int, bool, list[str]]:
        told.append(sqlite.limitations())
        return real()

    monkeypatch.setattr(sqlite, "_scan", scan)
    sqlite.attach(HOLDER)
    assert told == [[sqlite.COUNT_FAILED]]
    assert sqlite.limitations() == []
    del holder


def test_a_scan_keeps_nothing_of_a_closed_connection_alive():
    class Rows:
        def __call__(self, _cursor: object, row: object) -> object:
            return row

    rows = Rows()
    gone = weakref.ref(rows)
    connection = sqlite3.dbapi2.connect(":memory:")
    connection.row_factory = rows
    connection.close()
    _scanned_count()
    del connection, rows
    gc.collect()
    assert gone() is None


@pytest.mark.usefixtures("no_leftovers")
def test_detaching_between_test_installs_reuses_the_sqlite_scan(monkeypatch: pytest.MonkeyPatch):
    calls = _scan_calls(monkeypatch)
    sqlite.attach(HOLDER)
    sqlite.detach_all(keep_scan=True)  # the test reset runs between separate tests that each install sharpit
    sqlite.attach(HOLDER)
    assert len(calls) == 1


def _scan_calls(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    calls: list[None] = []
    real_scan = sqlite._scan

    def counting_scan() -> tuple[int, bool, list[str]]:
        calls.append(None)
        return real_scan()

    monkeypatch.setattr(sqlite, "_scan", counting_scan)
    sqlite.detach_all()
    gc.collect()  # a connection that an earlier test dropped does not go in between
    return calls


class _AppConnection(sqlite3.Connection):
    """An application's own connection factory."""


@pytest.mark.usefixtures("no_leftovers")
@pytest.mark.parametrize("factory", [sqlite3.Connection, _AppConnection])
def test_a_connection_opened_between_a_detach_and_the_next_attach_is_counted(factory: type[sqlite3.Connection]):
    sqlite.detach_all()
    gc.collect()  # garbage from earlier tests must not leave between the two scans
    sqlite.attach(HOLDER)
    before = sqlite.preexisting_connections()
    sqlite.detach(HOLDER)
    early = sqlite3.connect(":memory:", factory=factory)
    sqlite.attach(HOLDER)
    assert sqlite.preexisting_connections() == before + 1
    early.close()


@pytest.mark.usefixtures("no_leftovers")
def test_a_name_bound_to_connect_between_a_detach_and_the_next_attach_is_found(monkeypatch: pytest.MonkeyPatch):
    sqlite.detach_all()
    sqlite.attach(HOLDER)
    sqlite.detach(HOLDER)
    imported = types.ModuleType("imported_between")
    imported.connect = sqlite3.connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "imported_between", imported)
    sqlite.attach(HOLDER)
    assert "imported_between.connect" in sqlite._early


@pytest.mark.usefixtures("no_leftovers")
def test_an_application_restarted_with_nothing_opened_in_between_is_not_scanned_again(monkeypatch: pytest.MonkeyPatch):
    """Every lifespan restart attaches again: a scan each time would cost a heap walk per restart."""
    calls = _scan_calls(monkeypatch)
    for _ in range(3):
        sqlite.attach(HOLDER)
        traced = sqlite3.connect(":memory:")  # traced: its own class, never early
        sqlite.detach(HOLDER)
    traced.close()
    assert len(calls) == 1


def _owner_in(module: str, *, slots: bool = False) -> Any:
    """An instance of a class from ``module`` holding a fresh connection in ``con`` (``__slots__`` or ``__dict__``)."""
    namespace: dict[str, Any] = {"__name__": module}
    body = "    __slots__ = ('con',)\n" if slots else ""
    init = "    def __init__(self):\n        self.con = sqlite3.connect(':memory:')\n"
    source = f"import sqlite3\nclass Owner:\n{body}{init}"
    exec(source, namespace)
    return namespace["Owner"]()


def _fresh_count() -> int:
    """Pre-existing connections as a new scan sees them (``detach`` alone keeps the 60 s scan cache)."""
    sqlite.detach_all()
    gc.collect()  # garbage from earlier tests must not leave between the two scans a test compares
    sqlite.attach(HOLDER)
    return sqlite.preexisting_connections()


@pytest.mark.parametrize(("module", "slots"), [("coverage.sqlitedb", False), ("aiosqlite.core", True)])
def test_preexisting_count_excludes_owned_connection_and_counts_the_app_one(module: str, slots: bool):
    """An owner's connection (in its ``__dict__`` or ``__slots__``) is not early; an app connection beside it is.

    Council finding: these tests compared the cached scan with itself, so they passed with no owner rule at all.
    """
    baseline = _fresh_count()
    owner = _owner_in(module, slots=slots)
    app = sqlite3.dbapi2.connect(":memory:")
    assert _fresh_count() == baseline + 1
    app.close()
    owner.con.close()


class _HostileSlots:
    """Holds a connection directly and raises on ``__class__``, as a proxy can."""

    __slots__ = ("con",)

    @property
    def __class__(self) -> type:  # type: ignore[override]
        raise RuntimeError("hostile proxy")


def test_preexisting_count_excludes_an_owned_connection_a_hostile_object_also_holds():
    """Council finding: a hostile holder beside the owner no longer decides the count (the old walk raised on it)."""
    baseline = _fresh_count()
    owner = _owner_in("coverage.sqlitedb")
    hostile = _HostileSlots()
    hostile.con = owner.con
    assert _fresh_count() == baseline
    owner.con.close()
    del hostile


def _heap_walks(monkeypatch: pytest.MonkeyPatch, connections: int) -> int:
    """How many heap walks, of either function of ``gc``, one attach makes with ``connections`` early ones alive.

    Each connection sits in its own dict, so the ``__dict__`` level is exercised with ``connections`` dicts too.
    """
    early = [{"con": sqlite3.dbapi2.connect(":memory:")} for _ in range(connections)]
    calls = 0

    def counted(real: Callable[..., list[object]]) -> Callable[..., list[object]]:
        def counting(*args: object) -> list[object]:
            nonlocal calls
            calls += 1
            return real(*args)

        return counting

    sqlite.detach_all()  # clears the rescan cache: this attach must scan
    with monkeypatch.context() as patched:
        for name in ("get_objects", "get_referrers"):
            patched.setattr(gc, name, counted(getattr(gc, name)))
        sqlite.attach(HOLDER)
    sqlite.detach_all()
    for holder in early:
        holder["con"].close()
    return calls


def test_preexisting_count_walks_the_heap_a_fixed_number_of_times(monkeypatch: pytest.MonkeyPatch):
    """CI finding: one ``get_referrers`` heap walk per live connection made each attach cost heap x connections."""
    assert _heap_walks(monkeypatch, 50) <= 3  # one finds the connections, two look for their owners


def _calls(function: Callable[[], object]) -> int:
    """How many calls, of Python and of C functions, ``function`` makes."""
    made = 0

    def count(_frame: object, event: str, _arg: object) -> None:
        nonlocal made
        made += event in ("call", "c_call")

    sys.setprofile(count)
    try:
        function()
    finally:
        sys.setprofile(None)
    return made


def test_an_attach_makes_no_call_for_each_object_or_global(monkeypatch: pytest.MonkeyPatch):
    """A class check for each heap object and a loop for each module global were a third of an installation."""
    held = [[number] for number in range(20_000)]
    many = types.ModuleType("many_globals")
    vars(many).update({f"name_{number}": number for number in range(20_000)})
    before = _calls(sqlite.early_aliases)
    monkeypatch.setitem(sys.modules, "many_globals", many)
    assert _calls(sqlite.early_aliases) - before < 5_000
    with_list = _calls(sqlite._count_preexisting)
    del held
    gc.collect()
    assert with_list - _calls(sqlite._count_preexisting) < 5_000


@pytest.mark.parametrize(
    ("steps", "count", "blind"),
    [
        (("opened", "frozen"), 0, True),
        (("frozen", "opened"), 1, False),
        (("opened",), 1, False),
        (("opened", "frozen", "unfrozen"), 1, False),
    ],
    ids=["after", "before sqlite3 is imported", "never", "taken back"],
)
def test_a_scan_that_a_freeze_of_the_memory_blinds_is_told(steps: tuple[str, ...], count: int, blind: bool):
    """No walk sees what existed at a ``gc.freeze()``. The number of frozen objects does not tell of it: Python 3.12
    starts with some. The process is its own, for the tests run on a memory that may be frozen, and it starts
    without ``site``, through which coverage imports sqlite3 first."""
    code = {
        "opened": "import sqlite3; early = sqlite3.dbapi2.connect(':memory:')",
        "frozen": "gc.freeze()",
        "unfrozen": "gc.unfreeze()",
    }
    lines = [
        "import gc",
        *(code[step] for step in steps),
        "from sharpit.engine.sources import sqlite",
        "sqlite.attach('test')",
        "print(sqlite.preexisting_connections(), sqlite.is_scan_blind())",
    ]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    command = [sys.executable, "-S", "-c", "\n".join(lines)]
    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.split() == [str(count), str(blind)], done.stderr


def test_a_scan_raises_no_audit_event_for_each_object_or_global():
    """``id`` raises one per call, and a process with an audit hook pays for every one. The hook of this test cannot be
    removed again, so it lives in a process of its own."""
    code = (
        "import gc, sys, types\n"
        "from sharpit.engine.sources import sqlite\n"
        "held = [[number] for number in range(20_000)]\n"
        "many = types.ModuleType('many_globals')\n"
        "vars(many).update({f'name_{number}': number for number in range(20_000)})\n"
        "sys.modules['many_globals'] = many\n"
        "events = []\n"
        "sys.addaudithook(lambda event, _args: events.append(event))\n"
        "scanned = sqlite._scan()\n"
        "raised = len(events)\n"
        "print(raised, scanned)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    raised, _, scanned = done.stdout.strip().partition(" ")
    assert scanned == "(0, False, [])"
    assert int(raised) < 100


def test_a_scan_raises_no_audit_event_for_each_referrer_of_the_class_or_of_connect():
    """The scan looked into each referrer with a ``gc.get_referents`` of its own: how many events it raised depended on
    what the process had imported. The hook of this test cannot be removed again, so it lives in its own process.

    Coverage with ``sys.monitoring`` raises an event of its own for each line that runs for the first time, so a scan
    that takes every branch comes before the count."""
    code = (
        "import sqlite3, sys\n"
        "from sharpit.engine.sources import sqlite\n"
        "warm = [sqlite3.connect]\n"
        "sqlite._scan()\n"
        "assert sqlite._kept\n"
        "del warm\n"
        "sqlite._kept = False\n"
        "events = []\n"
        "sys.addaudithook(lambda event, _args: events.append(event))\n"
        "def raised():\n"
        "    events.clear()\n"
        "    sqlite._scan()\n"
        "    return len(events)\n"
        "before = raised()\n"
        "classes = [[sqlite3.Connection] for _ in range(500)]\n"
        "with_classes = raised()\n"
        "print(with_classes - before, sqlite._kept)\n"
        "both = [[sqlite3.Connection, sqlite3.connect] for _ in range(500)]\n"
        "print(raised() - with_classes, sqlite._kept)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["0", "False", "0", "True"]


def test_the_count_takes_every_untraced_class_and_no_traced_one():
    """A subclass of a caller's class counts too, one with two such parents once; the source's own classes never do."""

    class First(sqlite3.Connection):
        pass

    class Second(sqlite3.Connection):
        pass

    class Both(First, Second):
        pass

    traced = sqlite._traced(First, sqlite.TracedConnection)
    assert traced is not None

    gc.collect()  # garbage from earlier tests must not leave between the two counts
    before = sqlite._count_preexisting()
    kinds = (sqlite3.Connection, First, Second, Both, sqlite.TracedConnection, traced)
    conns = [sqlite3.dbapi2.connect(":memory:", factory=kind) for kind in kinds]
    try:
        assert sqlite._count_preexisting() - before == 4
    finally:
        for conn in conns:
            conn.close()


def test_a_traced_connection_that_holds_the_class_of_an_untraced_one_is_not_counted():
    """The walk looks for what refers to the class, and a connection refers to its row factory too."""
    gc.collect()  # garbage from earlier tests must not leave between the two counts
    before = sqlite._count_preexisting()
    traced = sqlite3.dbapi2.connect(":memory:", factory=sqlite.TracedConnection)
    traced.row_factory = sqlite3.Connection
    try:
        assert sqlite._count_preexisting() == before
    finally:
        traced.close()


def test_early_alias_detected(monkeypatch: pytest.MonkeyPatch):
    early = types.ModuleType("early_alias_module")
    early.connect = sqlite3.connect  # type: ignore[attr-defined]  # what `from sqlite3 import connect` binds
    early.dbapi2_connect = sqlite3.dbapi2.connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "early_alias_module", early)
    sqlite.attach(HOLDER)
    assert "early_alias_module.connect" in sqlite.early_aliases()
    assert "early_alias_module.dbapi2_connect" in sqlite.early_aliases()
    assert "sharpit.engine.sources.sqlite._real" not in sqlite.early_aliases()
    assert not any(alias.startswith(("sqlite3.", "_sqlite3.", "sqlalchemy.")) for alias in sqlite.early_aliases())


def test_traced_connection_survives_detach(sink: Sink):
    """A connection opened while attached keeps working after the patch is gone."""
    sqlite.attach(HOLDER)
    traced = sqlite3.connect(":memory:")
    sqlite.detach(HOLDER)
    assert traced.execute("select 7").fetchone() == (7,)
    traced.close()


class _Hostile:
    """A heap object whose ``__class__`` raises: ``isinstance`` on it runs this property."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        raise RuntimeError("hostile proxy")


def test_attach_survives_a_hostile_heap_object():
    """Review finding 2: counting pre-existing connections never makes attach raise or leaves half-attached state."""
    hostile = _Hostile()
    assert sqlite.attach(HOLDER) is True
    assert sqlite.is_attached() is True
    assert sqlite3.connect is not sqlite3.dbapi2.connect
    assert sqlite.attach(HOLDER) is False
    assert sqlite.detach(HOLDER) is True
    assert sqlite3.connect is sqlite3.dbapi2.connect
    del hostile


def test_attach_count_failure_falls_back_with_limitation(monkeypatch: pytest.MonkeyPatch):
    sqlite.detach_all()

    def boom() -> int:
        raise RuntimeError("heap walk failed")

    monkeypatch.setattr(sqlite, "_count_preexisting", boom)
    assert sqlite.attach(HOLDER) is True
    assert sqlite.preexisting_connections() == 0
    assert sqlite.COUNT_FAILED in sqlite.limitations()


def test_sqlalchemy_creator_connection_counted_once(sink: Sink):
    """Review finding 2: a ``creator`` calling ``sqlite3.connect`` inside SQLAlchemy stays the SQLAlchemy source."""
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy.pool import StaticPool

    sqlite.attach(HOLDER)
    assert sqla.attach_session() is True
    engine = sa.create_engine(
        "sqlite://", creator=lambda: sqlite3.connect(":memory:", check_same_thread=False), poolclass=StaticPool
    )
    with engine.connect() as connection:
        for _ in range(3):
            connection.execute(sa.text("select 1"))
    assert [e.source for e in sink.events] == ["sqlalchemy"] * 3


def test_sharpit_imports_without_sqlite3():
    """Review finding 3: a Python without ``_sqlite3`` still imports sharpit and its pytest plugin."""
    code = (
        "import sys\n"
        "sys.modules['sqlite3'] = None\n"
        "sys.modules['_sqlite3'] = None\n"
        "import sharpit\n"
        "import sharpit.pytest_plugin\n"
        "from sharpit.engine.sources import sqlite\n"
        "assert sqlite.attach('x') is False\n"
        "assert sqlite.is_attached() is False\n"
        "assert sqlite.limitations() == ['sqlite3 is not available in this Python build']\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.stderr.strip().splitlines()[-1:] == []
    assert done.returncode == 0


def test_limitations_does_not_rescan_modules(monkeypatch: pytest.MonkeyPatch):
    """Review finding 5: the module scan runs at attach, not on every SQL Trace GET."""
    sqlite.detach_all()
    calls: list[int] = []
    real_scan = sqlite.early_aliases
    monkeypatch.setattr(sqlite, "early_aliases", lambda: calls.append(1) or real_scan())
    sqlite.attach(HOLDER)
    for _ in range(5):
        sqlite.limitations()
    assert len(calls) == 1
