"""The classes of the application over ``sqlite3`` behave with the tracing as without it, and no statement is missed.

Each shape is one script. It runs with the stdlib's ``connect`` and with the tracing one, defines its classes anew each
time, and answers what it saw: results, and the type and text of errors. What was recorded is compared with ``sent``,
the texts that reach SQLite, in order.

Every case is derived: BootUI wraps a JDBC ``DataSource``, so there is no BootUI oracle for a class of the application.
"""

from __future__ import annotations

import abc
import contextlib
import pickle
import re
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

import pytest

from sharpit.engine.sources import dispatch, sqlite
from sharpit.engine.sources.dispatch import SqlEvent

HOLDER = "test"
MEMORY = ":memory:"
Connect = Callable[..., Any]


class Sink:
    def __init__(self) -> None:
        self.events: list[SqlEvent] = []

    def on_sql(self, event: SqlEvent, test: tuple[str, int, str] | None) -> None:
        del test
        self.events.append(event)


@pytest.fixture
def sink() -> Iterator[Sink]:
    sink = Sink()
    dispatch.set_session_sink(sink)  # type: ignore[arg-type]
    yield sink
    sqlite.detach_all(keep_scan=True)
    dispatch.set_session_sink(None)


def _told(call: Callable[[], Any]) -> Any:
    """What ``call`` answers, or the type and text of its error."""
    try:
        return call()
    except Exception as error:  # noqa: BLE001 - the error is the observation
        return type(error).__name__, re.sub(r"'(sqlite3\.|Traced)(Connection|Cursor)'", r"'\2'", str(error))


class Shape(NamedTuple):
    script: Callable[[Connect], list[Any]]
    sent: tuple[str, ...]


SHAPES: dict[str, Shape] = {}


def shape(*sent: str) -> Callable[[Callable[[Connect], list[Any]]], Callable[[Connect], list[Any]]]:
    def register(script: Callable[[Connect], list[Any]]) -> Callable[[Connect], list[Any]]:
        SHAPES[script.__name__] = Shape(script, sent)
        return script

    return register


# --- methods of the application's class -------------------------------------------------------------------------------


@shape("create table t (a)", "insert into t values (1)", "select a from t")
def guard(connect: Connect) -> list[Any]:
    class Guarded(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> Any:
            if sql.startswith("delete"):
                raise PermissionError("read-only guard of the application")
            return super().execute(sql, *args)

    conn = connect(MEMORY, factory=Guarded)
    conn.execute("create table t (a)")
    conn.execute("insert into t values (1)")
    refused = _told(lambda: conn.execute("delete from t"))
    return [refused, conn.execute("select a from t").fetchall()]


@shape("select 1", "select 2")
def methods_without_the_optional_parameters(connect: Connect) -> list[Any]:
    class Bare(sqlite3.Connection):
        def cursor(self) -> Any:  # type: ignore[override]
            return super().cursor()

        def execute(self, sql: str) -> Any:  # type: ignore[override]
            return super().execute(sql)

    conn = connect(MEMORY, factory=Bare)
    return [
        _told(lambda: conn.execute("select 1").fetchall()),
        _told(lambda: conn.cursor().execute("select 2").fetchall()),
    ]


@shape("create table t (a)", "insert into t values (?)", "select a from t")
def audit_of_every_method(connect: Connect) -> list[Any]:
    seen: list[str] = []

    class Audited(sqlite3.Connection):
        def execute(self, *args: Any) -> Any:
            seen.append(f"execute {args[0]}")
            return super().execute(*args)

        def executemany(self, *args: Any) -> Any:
            seen.append(f"executemany {args[0]}")
            return super().executemany(*args)

        def executescript(self, *args: Any) -> Any:
            seen.append(f"executescript {args[0]}")
            return super().executescript(*args)

    conn = connect(MEMORY, factory=Audited)
    conn.executescript("create table t (a)")
    count = conn.executemany("insert into t values (?)", [(1,), (2,)]).rowcount
    return [count, conn.execute("select a from t").fetchall(), seen]


@shape("select 1 /* tagged */", "create table t (a); /* tagged */", "insert into t values (?) /* tagged */")
def rewrite_in_a_cursor(connect: Connect) -> list[Any]:
    class Tagging(sqlite3.Cursor):
        def execute(self, sql: str, *args: Any) -> Any:
            return super().execute(sql + " /* tagged */", *args)

        def executemany(self, sql: str, *args: Any) -> Any:
            return super().executemany(sql + " /* tagged */", *args)

        def executescript(self, sql: str) -> Any:
            return super().executescript(sql + "; /* tagged */")

    cur = connect(MEMORY).cursor(Tagging)
    rows = cur.execute("select 1").fetchall()
    cur.executescript("create table t (a)")
    return [rows, cur.executemany("insert into t values (?)", [(1,), (2,)]).rowcount, type(cur).__name__]


@shape("select 1 + 1")
def rewrite_in_a_connection(connect: Connect) -> list[Any]:
    class Rewriting(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> Any:
            return super().execute(sql.replace("two", "1 + 1"), *args)

    return [connect(MEMORY, factory=Rewriting).execute("select two").fetchall()]


@shape("insert into t values (1)", "create table t (a)", "insert into t values (1)")
def retry(connect: Connect) -> list[Any]:
    class Retrying(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> Any:
            try:
                return super().execute(sql, *args)
            except sqlite3.OperationalError:
                super().execute("create table t (a)")
                return super().execute(sql, *args)

    return [connect(MEMORY, factory=Retrying).execute("insert into t values (1)").rowcount]


@shape("create table t (a)", "insert into t values (?)", "select a from t", "select count(*) from t")
def helpers_that_call_super(connect: Connect) -> list[Any]:
    class Helper(sqlite3.Connection):
        def fill(self, rows: list[tuple[int]]) -> int:
            super().executescript("create table t (a)")
            return super().executemany("insert into t values (?)", rows).rowcount

        def rows(self) -> list[Any]:
            return super().execute("select a from t").fetchall()

        def size(self) -> Any:
            return super().cursor().execute("select count(*) from t").fetchone()

    conn = connect(MEMORY, factory=Helper)
    return [conn.fill([(1,), (2,)]), conn.rows(), conn.size()]


@shape("select 1", "select 2", "create table t (a)", "insert into t values (?)")
def a_cursor_method_that_only_cursor_calls(connect: Connect) -> list[Any]:
    """``Connection.execute`` of the stdlib makes its cursor itself: it never calls ``cursor`` of the class."""
    made: list[str] = []

    class Named(sqlite3.Cursor):
        pass

    class Own(sqlite3.Connection):
        def cursor(self, *args: Any) -> Any:  # type: ignore[override]
            made.append("cursor")
            return super().cursor(Named)

    conn = connect(MEMORY, factory=Own)
    direct = conn.execute("select 1")
    own = conn.cursor().execute("select 2")
    conn.executescript("create table t (a)")
    conn.executemany("insert into t values (?)", [(1,)])
    return [isinstance(direct, Named), isinstance(own, Named), made]


# --- how the class is made --------------------------------------------------------------------------------------------


@shape("pragma foreign_keys = on", "pragma foreign_keys")
def an_init_with_a_statement(connect: Connect) -> list[Any]:
    class Prepared(sqlite3.Connection):
        def __init__(self, database: str, **kwargs: Any) -> None:
            super().__init__(database, **kwargs)
            self.label = database
            self.execute("pragma foreign_keys = on")

    conn = connect(MEMORY, factory=Prepared)
    return [conn.label, conn.execute("pragma foreign_keys").fetchall(), vars(conn)]


@shape("select 1", "select 2")
def slots(connect: Connect) -> list[Any]:
    class Slotted(sqlite3.Connection):
        __slots__ = ("label",)

    class SlottedCursor(sqlite3.Cursor):
        __slots__ = ("label",)

    conn = connect(MEMORY, factory=Slotted)
    conn.label = "mine"
    cur = conn.cursor(SlottedCursor)
    unknown = [_told(lambda: setattr(conn, "other", 1)), _told(lambda: setattr(cur, "other", 1))]
    return [conn.label, unknown, conn.execute("select 1").fetchall(), cur.execute("select 2").fetchall()]


@shape("select 1")
def abstract_classes(connect: Connect) -> list[Any]:
    class Base(sqlite3.Connection, abc.ABC):
        @abc.abstractmethod
        def name(self) -> str: ...

    class Concrete(Base):
        def name(self) -> str:
            return "concrete"

    conn = connect(MEMORY, factory=Concrete)
    return [_told(lambda: connect(MEMORY, factory=Base)), conn.name(), conn.execute("select 1").fetchall()]


@shape("select 1")
def a_generic_class(connect: Connect) -> list[Any]:
    class Typed[T](sqlite3.Connection):
        def one(self, _kind: T) -> Any:
            return self.execute("select 1").fetchone()

    return [connect(MEMORY, factory=Typed).one(int)]


@shape("select 1", "select 2", "select 3")
def several_bases(connect: Connect) -> list[Any]:
    seen: list[str] = []

    class Logs:
        def execute(self, *args: Any) -> Any:
            seen.append("logs")
            return super().execute(*args)  # type: ignore[misc]

    class First(sqlite3.Connection):
        def execute(self, *args: Any) -> Any:
            seen.append("first")
            return super().execute(*args)

    class Second(sqlite3.Connection):
        def execute(self, *args: Any) -> Any:
            seen.append("second")
            return super().execute(*args)

    class Before(Logs, sqlite3.Connection):
        pass

    class After(sqlite3.Connection, Logs):
        pass

    class Both(First, Second):
        pass

    rows = [
        connect(MEMORY, factory=kind).execute(f"select {n}").fetchall()
        for n, kind in enumerate((Before, After, Both), 1)
    ]
    return [rows, seen]


@shape("select 1")
def names_and_kinds(connect: Connect) -> list[Any]:
    class Named(sqlite3.Connection):
        """Of the application."""

    conn = connect(MEMORY, factory=Named)
    kind = type(conn)
    conn.execute("select 1")
    names = [kind.__name__, kind.__qualname__, kind.__module__, kind.__doc__, repr(conn).partition(" at ")[0]]
    return [names, isinstance(conn, Named), vars(conn), _told(lambda: conn.missing), _told(lambda: pickle.dumps(conn))]


# --- what the stdlib does with a connection ---------------------------------------------------------------------------


@shape("create table t (a)", "insert into t values (1)", "insert into t values (2)", "select a from t")
def the_connection_as_a_context(connect: Connect) -> list[Any]:
    class Mine(sqlite3.Connection):
        pass

    conn = connect(MEMORY, factory=Mine)
    conn.execute("create table t (a)")
    with conn as entered:
        conn.execute("insert into t values (1)")

    def failing() -> None:
        with conn:
            conn.execute("insert into t values (2)")
            raise KeyError("undone")

    return [entered is conn, _told(failing), conn.execute("select a from t").fetchall()]


@shape("create table t (a blob)", "insert into t values (zeroblob(3))", "select a from t")
def backup_blobs_and_rows(connect: Connect) -> list[Any]:
    class Mine(sqlite3.Connection):
        pass

    conn, copy = connect(MEMORY, factory=Mine), connect(MEMORY, factory=Mine)
    conn.execute("create table t (a blob)")
    conn.execute("insert into t values (zeroblob(3))")
    conn.commit()
    with conn.blobopen("t", "a", 1) as blob:
        blob.write(b"abc")
    conn.commit()
    conn.backup(copy)
    copy.row_factory = sqlite3.Row
    return [[dict(row) for row in copy.execute("select a from t")]]


@shape("select 1 as n", "select 2 as n", "select 3 as n")
def row_factories(connect: Connect) -> list[Any]:
    class Named(sqlite3.Cursor):
        pass

    conn = connect(MEMORY)
    conn.row_factory = lambda cur, row: (cur.description[0][0], *row)
    cursors = [conn, conn.cursor(sqlite3.Cursor), conn.cursor(factory=Named)]
    return [cur.execute(f"select {n} as n").fetchall() for n, cur in enumerate(cursors, 1)]


@shape("select * from missing")
def errors(connect: Connect) -> list[Any]:
    class Mine(sqlite3.Connection):
        pass

    conn = connect(MEMORY, factory=Mine)
    found: list[Any] = []
    try:
        conn.execute("select * from missing")
    except sqlite3.Error as error:
        copied = pickle.loads(pickle.dumps(error))
        found = [type(copied), copied.args, error.sqlite_errorcode, error.__cause__, error.__context__]
    return found


@shape()
def wrong_arguments(connect: Connect) -> list[Any]:
    conn = connect(MEMORY)
    calls: list[Callable[[], Any]] = [
        lambda: conn.cursor(None),
        lambda: conn.cursor(int),
        lambda: conn.cursor(factory="Cursor"),
        lambda: setattr(conn, "label", "mine"),
    ]
    return [_told(call)[0] for call in calls]


# --- cursors of the application ---------------------------------------------------------------------------------------


@shape("select 1")
def a_cursor_that_was_not_initialized(connect: Connect) -> list[Any]:
    class Forgot(sqlite3.Cursor):
        def __init__(self, _connection: Any) -> None:
            pass

    return [_told(lambda: connect(MEMORY).cursor(Forgot).execute("select 1"))]


@shape("select 1")
def a_cursor_with_attributes_of_its_own(connect: Connect) -> list[Any]:
    """The tracing reads the count and the connection of the stdlib: a property of the application may do work."""
    asked: list[str] = []

    class Busy(sqlite3.Cursor):
        @property
        def rowcount(self) -> int:  # type: ignore[override]
            asked.append("rowcount")
            raise RuntimeError("asks the server")

        @property
        def connection(self) -> Any:  # type: ignore[override]
            asked.append("connection")
            raise RuntimeError("asks the server")

    return [connect(MEMORY).cursor(Busy).execute("select 1").fetchall(), asked]


@pytest.mark.parametrize("name", list(SHAPES))
def test_a_class_of_the_application_works_with_the_tracing_as_without(name: str, sink: Sink):
    script, sent = SHAPES[name]
    without = script(sqlite3.dbapi2.connect)
    assert sink.events == []
    sqlite.attach(HOLDER)
    traced = _told(lambda: script(sqlite3.connect))
    assert traced == without
    assert [event.sql for event in sink.events] == list(sent)
    assert sqlite.FACTORY_PASSED_THROUGH not in sqlite.limitations()


# --- what is not traced, and told -------------------------------------------------------------------------------------


def _a_function(connect: Connect) -> list[Any]:
    conn = connect(MEMORY, factory=lambda *args, **_kwargs: sqlite3.Connection(*args))
    return [conn.execute("select 1").fetchall()]


def _a_cursor_function(connect: Connect) -> list[Any]:
    conn = connect(MEMORY)
    return [conn.cursor(lambda owner: sqlite3.Cursor(owner)).execute("select 1").fetchall()]


def _a_registry(connect: Connect) -> list[Any]:
    """A class for each subclass is of the application: one of sharpit must not come to it."""
    kinds: list[str] = []

    class Registered(sqlite3.Connection):
        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            kinds.append(cls.__name__)

    class Mine(Registered):
        pass

    return [connect(MEMORY, factory=Mine).execute("select 1").fetchall(), kinds]


def _a_required_keyword(connect: Connect) -> list[Any]:
    class Labelled(sqlite3.Connection):
        def __init_subclass__(cls, *, label: str) -> None:
            cls.label = label

    class Mine(Labelled, label="mine"):
        pass

    return [_told(lambda: connect(MEMORY, factory=Mine).execute("select 1").fetchall())]


def _a_metaclass(hook: str) -> Callable[[Connect], list[Any]]:
    def script(connect: Connect) -> list[Any]:
        made: list[str] = []

        def note(cls: Any, name: Any, *args: Any) -> Any:
            made.append(name)
            return getattr(type, hook)(cls, name, *args)

        meta = type("Meta", (type,), {hook: note})
        kind = meta("Mine", (sqlite3.Connection,), {})
        return [connect(MEMORY, factory=kind).execute("select 1").fetchall(), made]

    return script


def _a_metaclass_that_refuses_mro(*, cursor: bool) -> Callable[[Connect], list[Any]]:
    def script(connect: Connect) -> list[Any]:
        class Meta(type):
            def __getattribute__(cls, name: str) -> Any:
                if name == "__mro__":
                    raise RuntimeError("host metaclass")
                return super().__getattribute__(name)

        base = sqlite3.Cursor if cursor else sqlite3.Connection
        kind = Meta("Mine", (base,), {})
        target = connect(MEMORY).cursor(kind) if cursor else connect(MEMORY, factory=kind)
        return [target.execute("select 1").fetchall()]

    return script


NOT_TRACED: dict[str, Callable[[Connect], list[Any]]] = {
    "function": _a_function,
    "cursor function": _a_cursor_function,
    "registry": _a_registry,
    "required keyword": _a_required_keyword,
    "metaclass __new__": _a_metaclass("__new__"),
    "metaclass __init__": _a_metaclass("__init__"),
    "metaclass __mro__ error": _a_metaclass_that_refuses_mro(cursor=False),
    "cursor metaclass __mro__ error": _a_metaclass_that_refuses_mro(cursor=True),
}


@pytest.mark.parametrize("name", list(NOT_TRACED))
def test_what_cannot_be_traced_works_as_without_and_is_a_limitation(name: str, sink: Sink):
    without = NOT_TRACED[name](sqlite3.dbapi2.connect)
    sqlite.attach(HOLDER)
    told_before = sqlite.FACTORY_PASSED_THROUGH in sqlite.limitations()
    traced = _told(lambda: NOT_TRACED[name](sqlite3.connect))
    assert traced == without
    assert sink.events == []
    assert (told_before, sqlite.FACTORY_PASSED_THROUGH in sqlite.limitations()) == (False, True)


@pytest.mark.parametrize("factory", [None, 3])
def test_a_factory_that_is_none_raises_as_without(factory: Any):
    without = _told(lambda: sqlite3.dbapi2.connect(MEMORY, factory=factory))
    sqlite.attach(HOLDER)
    assert _told(lambda: sqlite3.connect(MEMORY, factory=factory)) == without
    sqlite.detach_all(keep_scan=True)


def test_a_dump_gives_the_same_lines_and_records_its_reads(sink: Sink):
    """``iterdump`` asks the connection for a cursor, so its statements come through the class."""

    def script(connect: Connect) -> list[str]:
        class Mine(sqlite3.Connection):
            pass

        conn = connect(MEMORY, factory=Mine)
        conn.executescript("create table t (a); insert into t values (1);")
        return list(conn.iterdump())

    without = script(sqlite3.dbapi2.connect)
    sqlite.attach(HOLDER)
    assert script(sqlite3.connect) == without
    reads = [event.sql for event in sink.events][1:]
    assert len(reads) == len(set(reads))
    assert any('FROM "t"' in sql for sql in reads)


def test_sqlalchemy_records_a_statement_of_an_application_class_once(sink: Sink):
    """A ``creator`` that opens a class of the application inside the pool stays the source of SQLAlchemy."""
    sa = pytest.importorskip("sqlalchemy")
    from sharpit.engine import sqla

    class Mine(sqlite3.Connection):
        def execute(self, *args: Any) -> Any:
            return super().execute(*args)

    sqlite.attach(HOLDER)
    with contextlib.ExitStack() as after:
        assert sqla.attach_session() is True
        after.callback(sqla.detach_session)
        engine = sa.create_engine("sqlite://", creator=lambda: sqlite3.connect(MEMORY, factory=Mine))
        after.callback(engine.dispose)
        with engine.connect() as connection:
            connection.execute(sa.text("select 1"))
    assert [event.source for event in sink.events] == ["sqlalchemy"]


def test_a_traced_connection_that_is_handed_to_sqlalchemy_is_recorded_by_both_sources(sink: Sink):
    """Opened outside the pool, it belongs to the application and to SQLAlchemy: counted twice, never missed."""
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy.pool import StaticPool

    from sharpit.engine import sqla

    sqlite.attach(HOLDER)
    shared = sqlite3.connect(MEMORY)
    engine = sa.create_engine("sqlite://", creator=lambda: shared, poolclass=StaticPool)
    with engine.connect():
        pass  # the first connection of an engine asks SQLite about itself
    sink.events.clear()
    with contextlib.ExitStack() as after:
        assert sqla.attach_session() is True
        after.callback(sqla.detach_session)
        after.callback(engine.dispose)
        with engine.connect() as connection:
            connection.execute(sa.text("select 7"))
    assert [event.source for event in sink.events if event.sql == "select 7"] == ["sqlite3", "sqlalchemy"]


def test_aiosqlite_opens_a_class_of_the_application_as_it_is(sink: Sink):
    aiosqlite = pytest.importorskip("aiosqlite")
    import asyncio

    class Mine(sqlite3.Connection):
        def execute(self, *args: Any) -> Any:
            return super().execute(*args)

    async def run() -> tuple[type, Any]:
        async with aiosqlite.connect(MEMORY, factory=Mine) as connection:
            cursor = await connection.execute("select 1")
            return type(connection._conn), await cursor.fetchall()

    sqlite.attach(HOLDER)
    kind, rows = asyncio.run(run())
    assert kind is Mine
    assert [tuple(row) for row in rows] == [(1,)]
    assert sink.events == []
