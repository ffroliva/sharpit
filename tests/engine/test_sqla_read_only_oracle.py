"""Read-only reads on Oracle: a session proved read-only before the read runs, given back as it was, or no read.

The driver here is a stand-in for python-oracledb, below a real SQLAlchemy engine. It behaves as Oracle Database Free
23 did when it was asked: SET TRANSACTION READ ONLY succeeds under autocommit and for SYS without binding either, DDL
ends a read-only transaction, and ``call_timeout`` stays on a connection that goes back to the pool.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.sqla import readonly

pytestmark = pytest.mark.needs_sqlalchemy
sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("greenlet")
create_async_engine = pytest.importorskip("sqlalchemy.ext.asyncio").create_async_engine
OracledbAdaptDBAPI = pytest.importorskip("sqlalchemy.dialects.oracle.oracledb").OracledbAdaptDBAPI
NullPool, StaticPool = pytest.importorskip("sqlalchemy.pool").NullPool, sa.pool.StaticPool

SET = "SET TRANSACTION READ ONLY"
SELECT = "SELECT 1 FROM SYS.DUAL"
INSERT = "INSERT INTO app.t (id) VALUES (1)"
SLOW = "SELECT slow FROM SYS.DUAL"
LOST = "SELECT lost FROM SYS.DUAL"


class _Error(Exception):
    pass


class _InterfaceError(_Error):
    pass


class _DatabaseError(_Error):
    pass


class _OperationalError(_DatabaseError):
    pass


class _Info:
    """What python-oracledb puts in ``error.args[0]``; ``code`` is 0 for the driver's own ``DPY-`` errors."""

    def __init__(self, full_code: str) -> None:
        self.full_code = full_code
        self.code = int(full_code[4:]) if full_code.startswith("ORA-") else 0

    def __str__(self) -> str:
        return f"{self.full_code}: text of the driver"


def _ora(full_code: str, kind: type[_Error] = _DatabaseError) -> _Error:
    return kind(_Info(full_code))


@dataclass
class _Server:
    """One Oracle server: the login's identity, the faults a test asks for, and every statement that arrived."""

    user: Any = "APP"
    is_dba: Any = "FALSE"
    fail: dict[str, list[str]] = field(default_factory=dict)  # statement -> error codes, one per call
    armed: bool = False  # the faults begin with sharpit's read, not with SQLAlchemy's own first connection
    autocommit: Any = False
    no_autocommit: bool = False
    timeout: int = 0
    timeout_fault: str = ""  # "missing", "refused", or "restore": only the first value cannot be set again
    log: list[str] = field(default_factory=list)
    connections: list[_Connection] = field(default_factory=list)
    slow: Callable[[], None] = lambda: None
    pool: _DriverPool | None = None


class _DriverPool:
    """``oracledb.create_pool()``: ``close()`` gives the session back and kills the handle, only ``drop`` ends it."""

    def __init__(self, server: _Server) -> None:
        self.server, self.free, self.dropped = server, list[_Connection](), list[_Connection]()
        server.pool = self

    def acquire(self) -> _Connection:
        return self.free.pop() if self.free else _Connection(self.server)

    async def acquire_async(self) -> _Connection:
        return self.free.pop() if self.free else _AsyncConnection(self.server)

    def drop(self, connection: _Connection) -> Any:
        async def awaited() -> None:
            self._end(connection)

        return awaited() if isinstance(connection, _AsyncConnection) else self._end(connection)

    def _end(self, connection: _Connection) -> None:
        connection.closed = True
        self.dropped.append(connection)


class _Connection:
    version = "23.26.0.0.0"
    thin = True
    outputtypehandler = None
    stmtcachesize = 20
    max_identifier_length = 128

    def __init__(self, server: _Server) -> None:
        self.server, self.closed, self.transaction = server, False, ""
        self._pool = self._home = server.pool
        self._autocommit, self._timeout, self._touched = server.autocommit, server.timeout, False
        server.connections.append(self)

    @property
    def autocommit(self) -> Any:
        if self.server.no_autocommit:
            raise AttributeError("autocommit")
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: Any) -> None:
        self._autocommit = value

    @property
    def call_timeout(self) -> int:
        if self.server.timeout_fault == "missing":
            raise AttributeError("call_timeout")
        return self._timeout

    @call_timeout.setter
    def call_timeout(self, value: int) -> None:
        if self.closed:
            raise _ora("DPY-1001", _InterfaceError)
        fault = self.server.timeout_fault
        if fault == "refused" or (fault == "restore" and value == self.server.timeout and self._touched):
            raise _ora("DPY-3001")
        self._timeout, self._touched = value, True

    def _faults(self, sql: str) -> None:
        if self.closed:
            raise _ora("DPY-1001", _InterfaceError)
        self.server.log.append(sql)
        codes = self.server.fail.get(sql)
        if codes and self.server.armed:
            raise _ora(codes.pop(0))
        if sql == LOST:
            self.closed = True
            raise _ora("DPY-4011", _OperationalError)
        if sql == SLOW:
            self.server.slow()

    def run(self, sql: str) -> list[tuple[Any, ...]]:
        self._faults(sql)
        if sql == SET:
            if self.transaction:
                raise _ora("ORA-01453")
            self.transaction = "" if self._autocommit else "read only"
        elif sql.startswith("INSERT"):
            if self.transaction == "read only" and self.server.user != "SYS":
                raise _ora("ORA-01456")
            self.transaction = "" if self._autocommit else "read write"
        elif sql.startswith("CREATE"):
            self.transaction = ""
        elif "'ISDBA'" in sql:
            return [(self.server.user, self.server.is_dba)]
        return [("1.1",)] if "SELECT" in sql.upper() else []

    def rollback(self) -> None:
        self.server.log.append("ROLLBACK")
        codes = self.server.fail.get("ROLLBACK")
        if codes and self.server.armed:
            raise _ora(codes.pop(0))
        self.transaction = ""

    def commit(self) -> None:
        self.server.log.append("COMMIT")
        self.transaction = ""

    def close(self) -> None:
        if self.closed:
            raise _ora("DPY-1001", _InterfaceError)
        if self._home is not None:
            self._home.free.append(copy.copy(self))  # the same session, behind the next handle
        self.closed = True

    def cursor(self) -> _Cursor:
        return _Cursor(self)


class _Cursor:
    arraysize = 100
    rowcount = -1
    lastrowid = None
    outputtypehandler = None

    def __init__(self, connection: _Connection) -> None:
        self.connection, self.rows, self.description = connection, list[tuple[Any, ...]](), None

    def execute(self, sql: str, _parameters: Any = None) -> None:
        self.rows = self.connection.run(sql)
        columns = len(self.rows[0]) if self.rows else 0
        self.description = [(f"C{n}", None, None, None, None, None, None) for n in range(columns)] or None

    def executemany(self, sql: str, _parameters: Any = None) -> None:
        self.connection.run(sql)

    def fetchone(self) -> Any:
        return self.rows.pop(0) if self.rows else None

    def fetchall(self) -> list[Any]:
        rows, self.rows = self.rows, []
        return rows

    def fetchmany(self, _size: int = 0) -> list[Any]:
        return self.fetchall()

    def close(self) -> None:
        self.rows = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _AsyncConnection(_Connection):
    async def rollback(self) -> None:
        super().rollback()

    async def commit(self) -> None:
        super().commit()

    async def close(self) -> None:
        super().close()

    def cursor(self) -> _AsyncCursor:
        return _AsyncCursor(self)


class _AsyncCursor(_Cursor):
    async def execute(self, sql: str, _parameters: Any = None) -> None:
        super().execute(sql)
        if sql == SLOW:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.connection.closed = True  # the driver drops the connection of a cancelled call
                raise

    async def fetchall(self) -> list[Any]:
        return super().fetchall()

    async def __aenter__(self) -> _AsyncCursor:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()


def _driver(server: _Server, version: str = "26.2.0") -> ModuleType:
    module = ModuleType("oracledb")
    module.version = version  # type: ignore[attr-defined]
    module.paramstyle = "named"  # type: ignore[attr-defined]
    for name in [
        "DATETIME",
        "DB_TYPE_NVARCHAR",
        "DB_TYPE_VARCHAR",
        "DB_TYPE_RAW",
        "NCLOB",
        "CLOB",
        "LOB",
        "BLOB",
        "NCHAR",
        "FIXED_NCHAR",
        "FIXED_CHAR",
        "TIMESTAMP",
        "NATIVE_FLOAT",
        "STRING",
        "NUMBER",
    ]:
        setattr(module, name, name)
    for name in ("NotSupportedError", "ProgrammingError", "IntegrityError", "DataError", "InternalError"):
        setattr(module, name, type(name, (_DatabaseError,), {}))
    module.Error, module.DatabaseError = _Error, _DatabaseError  # type: ignore[attr-defined]
    module.InterfaceError, module.OperationalError = _InterfaceError, _OperationalError  # type: ignore[attr-defined]

    async def connect_async(**_options: Any) -> _AsyncConnection:
        return _AsyncConnection(server)

    module.connect = lambda **_options: _Connection(server)  # type: ignore[attr-defined]
    module.connect_async = connect_async  # type: ignore[attr-defined]
    module.makedsn = lambda *_args, **_options: "dsn"  # type: ignore[attr-defined]
    return module


def _acquire(pool: _DriverPool, driver: str) -> Callable[..., Any]:
    return pool.acquire_async if driver == "oracledb_async" else pool.acquire


def _engine(server: _Server, driver: str = "oracledb", **options: Any) -> Any:
    """One pooled connection, no reset by the pool: what the read leaves on the connection is what the app gets."""
    if "poolclass" not in options:
        options |= {"pool_size": 1, "max_overflow": 0, "pool_reset_on_return": None}
    if server.pool is not None:
        options |= {"async_creator" if driver == "oracledb_async" else "creator": _acquire(server.pool, driver)}
    if driver == "oracledb_async":
        module = OracledbAdaptDBAPI(_driver(server))
        return create_async_engine("oracle+oracledb_async://app@db/x", module=module, **options)
    module = _driver(server, "8.3.0") if driver == "cx_oracle" else _driver(server)
    return sa.create_engine(f"oracle+{driver}://app@db/x", module=module, **options)


def _outcome(
    engine: Any, server: _Server, fn: Callable[[Any], Any] | None = None, **options: Any
) -> tuple[Any, list[str]]:
    """The read's result or exception, and ``["fn"]`` when the read ran."""
    ran: list[str] = []

    def default(conn: Any) -> Any:
        ran.append("fn")
        return (fn or (lambda c: c.exec_driver_sql(SELECT).scalar()))(conn)

    async def read() -> Any:
        # the dialect's own questions on the first connection are SQLAlchemy's, not sharpit's
        if engine.dialect.is_async:
            async with engine.connect():
                pass
        else:
            with engine.connect():
                pass
        server.log.clear()
        server.armed = True
        try:
            return await sqla.run_db_read(engine, default, 5.0, **{"read_only": True, "oracle": True, **options})
        except Exception as exc:  # noqa: BLE001 - the tests assert on what came back
            return exc

    return asyncio.run(read()), ran


def _reason(outcome: Any) -> str:
    return outcome.reason if isinstance(outcome, sqla.ReadOnlyUnavailable) else f"not refused: {outcome!r}"


def _pooled(engine: Any) -> _Connection:
    """The driver connection that the application gets next (a sync engine)."""
    with engine.connect() as conn:
        return conn.connection.driver_connection


@pytest.fixture(params=["oracledb", "oracledb_async"])
def driver(request: pytest.FixtureRequest) -> Iterator[str]:
    yield request.param


# --- the transaction ------------------------------------------------------------------------------------------------


def test_the_read_only_transaction_comes_before_every_select(driver: str) -> None:
    server = _Server()

    outcome, _ran = _outcome(_engine(server, driver), server)

    assert outcome == "1.1"
    assert server.log == [SET, readonly.ORACLE_SESSION, SELECT, "ROLLBACK"]


def test_a_failed_read_ends_with_a_rollback(driver: str) -> None:
    server = _Server(fail={SELECT: ["ORA-00942"]})

    outcome, ran = _outcome(_engine(server, driver), server)

    assert "ORA-00942" in str(outcome)
    assert ran == ["fn"]
    assert server.log == [SET, readonly.ORACLE_SESSION, SELECT, "ROLLBACK"]


def test_an_open_transaction_is_rolled_back_once_and_the_read_runs() -> None:
    server = _Server()
    engine = _engine(server)

    @sa.event.listens_for(engine, "checkout")
    def write(dbapi_connection: Any, _record: Any, _proxy: Any) -> None:
        dbapi_connection.cursor().execute(INSERT)

    outcome, _ran = _outcome(engine, server)

    assert outcome == "1.1"
    assert server.log == [INSERT, SET, "ROLLBACK", SET, readonly.ORACLE_SESSION, SELECT, "ROLLBACK"]


def test_a_second_open_transaction_refuses_the_read(driver: str) -> None:
    server = _Server(fail={SET: ["ORA-01453", "ORA-01453"]})

    outcome, ran = _outcome(_engine(server, driver), server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == [SET, "ROLLBACK", SET, "ROLLBACK"]


def test_a_server_that_refuses_the_read_only_transaction_is_not_read(driver: str) -> None:
    server = _Server(fail={SET: ["ORA-00900"]})

    outcome, ran = _outcome(_engine(server, driver), server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == [SET, "ROLLBACK"]


def _code(outcome: Any) -> str:
    """The driver's own code when its error came through, else what came instead."""
    error = getattr(outcome, "orig", None)
    return error.args[0].full_code if error is not None else f"{type(outcome).__name__}: {outcome}"


@pytest.mark.parametrize(
    "code", ["DPY-4024", "ORA-01013", "DPY-4011", "ORA-03113", "ORA-03135", "ORA-01012", "ORA-00028"]
)
@pytest.mark.parametrize("statement", [SET, readonly.ORACLE_SESSION], ids=["transaction", "account"])
def test_a_timeout_or_a_lost_connection_keeps_its_own_error(statement: str, code: str, driver: str) -> None:
    server = _Server(fail={statement: [code]})

    outcome, ran = _outcome(_engine(server, driver), server)

    assert _code(outcome) == code
    assert outcome.__cause__ is outcome.orig
    assert ran == []


def test_a_timeout_of_the_second_attempt_keeps_its_own_error() -> None:
    server = _Server(fail={SET: ["ORA-01453", "DPY-4024"]})

    outcome, ran = _outcome(_engine(server), server)

    assert _code(outcome) == "DPY-4024"
    assert ran == []


# --- autocommit -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("server", [_Server(no_autocommit=True), _Server(autocommit=None), _Server(autocommit=0)])
def test_an_unknown_autocommit_state_refuses_before_any_statement(server: _Server, driver: str) -> None:
    outcome, ran = _outcome(_engine(server, driver), server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == []


# ported: OracleInsightServiceTests.refusesManualCommitSkipsImpostorServersAndQuarantinesUnrestorableConnection
# (the mirrored condition: SQLAlchemy is always in manual-commit mode)
def test_an_autocommit_engine_is_refused_before_any_statement(driver: str) -> None:
    server = _Server()

    outcome, ran = _outcome(_engine(server, driver, isolation_level="AUTOCOMMIT"), server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == []


def test_autocommit_switched_on_as_the_transaction_begins_refuses_the_read() -> None:
    server = _Server()
    engine = _engine(server)

    @sa.event.listens_for(engine, "begin")
    def switch(conn: Any) -> None:
        conn.connection.driver_connection.autocommit = True

    outcome, ran = _outcome(engine, server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []


# --- the account ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("user", "is_dba"),
    [
        ("SYS", "TRUE"),
        ("SYS", "FALSE"),
        ("sys", "FALSE"),
        ("APP", "TRUE"),
        ("SYSBACKUP", "FALSE"),
        ("SYSDG", "FALSE"),
        ("SYSKM", "FALSE"),
        ("SYSRAC", "FALSE"),
        ("PUBLIC", "FALSE"),
        (None, "FALSE"),
        ("", "FALSE"),
        ("APP", None),
        ("APP", ""),
    ],
)
def test_an_administrative_or_unknown_account_is_refused(user: Any, is_dba: Any) -> None:
    server = _Server(user=user, is_dba=is_dba)

    outcome, ran = _outcome(_engine(server), server)

    assert _reason(outcome) == readonly.ORACLE_ACCOUNT_REFUSED
    assert ran == []
    assert server.log == [SET, readonly.ORACLE_SESSION, "ROLLBACK"]


def test_an_account_that_cannot_be_read_is_refused(driver: str) -> None:
    server = _Server(fail={readonly.ORACLE_SESSION: ["ORA-00942"]})

    outcome, ran = _outcome(_engine(server, driver), server)

    assert _reason(outcome) == readonly.ORACLE_ACCOUNT_REFUSED
    assert ran == []


def test_system_is_read() -> None:
    server = _Server(user="SYSTEM")

    outcome, _ran = _outcome(_engine(server), server)

    assert outcome == "1.1"


# --- statements of the read -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE d (id NUMBER)",
        "BEGIN app.p; END;",
        INSERT,
        "SELECTED",
        "/* a */ /* SELECT */ DROP TABLE d",
        "/* a */ DROP TABLE d /* b */ SELECT 1",
        "-- SELECT\nDROP TABLE d",
    ],
)
def test_only_a_select_reaches_the_server(sql: str, driver: str) -> None:
    server = _Server()

    outcome, _ran = _outcome(_engine(server, driver), server, lambda c: c.exec_driver_sql(sql))

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert sql not in server.log


def _rewrite(engine: Any, before: str, after: str) -> None:
    """A listener of the application that replaces a statement, as ``retval=True`` lets it."""

    @sa.event.listens_for(getattr(engine, "sync_engine", engine), "before_cursor_execute", retval=True)
    def replace(_conn: Any, _cursor: Any, sql: str, parameters: Any, _context: Any, _many: bool) -> tuple[str, Any]:
        return (after if sql == before else sql), parameters


def test_a_select_that_a_listener_replaced_is_not_sent(driver: str) -> None:
    server = _Server()
    engine = _engine(server, driver)
    _rewrite(engine, SELECT, "CREATE TABLE d (id NUMBER)")

    outcome, _ran = _outcome(engine, server)

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert server.log == [SET, readonly.ORACLE_SESSION, "ROLLBACK"]


@pytest.mark.parametrize(
    "read",
    [
        lambda c: c.exec_driver_sql(SELECT, [{"a": 1}, {"a": 2}]),
        lambda c: c.execution_options(no_parameters=True).exec_driver_sql(SELECT),
    ],
    ids=["executemany", "no parameters"],
)
def test_a_replaced_select_is_not_sent_by_another_way_to_the_driver(read: Callable[[Any], Any]) -> None:
    server = _Server()
    engine = _engine(server)
    _rewrite(engine, SELECT, "CREATE TABLE d (id NUMBER)")

    outcome, _ran = _outcome(engine, server, read)

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert server.log == [SET, readonly.ORACLE_SESSION, "ROLLBACK"]


def test_an_account_query_that_a_listener_replaced_is_not_sent() -> None:
    server = _Server()
    engine = _engine(server)
    _rewrite(engine, readonly.ORACLE_SESSION, INSERT)

    outcome, ran = _outcome(engine, server)

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert ran == []
    assert INSERT not in server.log


def test_a_read_only_statement_that_a_listener_replaced_refuses_the_read() -> None:
    server = _Server()
    engine = _engine(server)
    _rewrite(engine, SET, "SET TRANSACTION READ WRITE")

    outcome, ran = _outcome(engine, server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert "SET TRANSACTION READ WRITE" not in server.log


def test_a_refused_statement_does_not_reach_the_listeners_of_the_application() -> None:
    server = _Server()
    engine = _engine(server)
    seen: list[str] = []
    sa.event.listen(engine, "before_cursor_execute", lambda _c, _cursor, sql, *_rest: seen.append(sql))

    outcome, _ran = _outcome(engine, server, lambda c: c.exec_driver_sql(INSERT))

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert INSERT not in seen


def test_a_read_leaves_the_engine_of_the_application_as_it_was() -> None:
    server = _Server()
    engine = _engine(server)
    dialect = engine.dialect

    outcome, _ran = _outcome(engine, server, lambda c: c.execute(sa.text(SELECT)).scalar())

    assert outcome == "1.1"
    assert len(engine._compiled_cache) == 0  # an entry would hold the read's own dialect
    assert engine.dialect is dialect
    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT)
    assert server.log[-2:] == [INSERT, "COMMIT"]


def test_a_listener_may_add_a_comment_to_each_statement() -> None:
    server = _Server()
    engine = _engine(server)
    _rewrite(engine, SELECT, f"/* app:orders */ {SELECT}")

    outcome, _ran = _outcome(engine, server)

    assert outcome == "1.1"


def test_a_marked_select_reaches_the_server() -> None:
    server = _Server()
    sql = f"/* sharpit:oracle */ {SELECT}"

    outcome, _ran = _outcome(_engine(server), server, lambda c: c.exec_driver_sql(sql).scalar())

    assert outcome == "1.1"


@pytest.mark.parametrize("end", ["commit", "rollback"])
def test_nothing_is_read_after_the_read_only_transaction_ended(end: str) -> None:
    server = _Server()

    def read(conn: Any) -> Any:
        getattr(conn, end)()
        return conn.exec_driver_sql(SELECT).scalar()

    outcome, _ran = _outcome(_engine(server), server, read)

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert SELECT not in server.log


def test_a_read_does_not_go_on_over_a_new_connection_after_a_lost_one() -> None:
    server = _Server()

    def read(conn: Any) -> Any:
        with contextlib.suppress(sa.exc.DBAPIError):
            conn.exec_driver_sql(LOST)
        conn.rollback()
        return conn.exec_driver_sql(SELECT).scalar()

    outcome, _ran = _outcome(_engine(server), server, read)

    assert _reason(outcome) == readonly.ORACLE_STATEMENT_REFUSED
    assert SELECT not in server.log


def test_the_application_can_write_on_the_connection_afterwards() -> None:
    server = _Server()
    engine = _engine(server)
    _outcome(engine, server)

    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT)

    assert server.log[-2:] == [INSERT, "COMMIT"]
    assert len(server.connections) == 1


# --- the call timeout -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("saved", "during"), [(0, 5000), (9000, 5000), (2000, 2000)])
def test_the_call_timeout_bounds_the_read_and_is_put_back(saved: int, during: int, driver: str) -> None:
    server = _Server(timeout=saved)

    seen, _ran = _outcome(_engine(server, driver), server, lambda c: c.connection.driver_connection.call_timeout)

    assert seen == during
    assert server.connections[0].call_timeout == saved


@pytest.mark.parametrize(
    "fail",
    [{SELECT: ["ORA-00942"]}, {SET: ["ORA-01453", "ORA-01453"]}, {SET: ["ORA-00900"]}, {"account": ["SYS"]}],
    ids=["failed read", "open transaction", "refused", "SYS"],
)
def test_the_call_timeout_is_put_back_when_the_read_does_not_succeed(fail: dict[str, list[str]]) -> None:
    server = _Server(timeout=9000, fail=fail, user="SYS" if "account" in fail else "APP")
    engine = _engine(server)

    outcome, _ran = _outcome(engine, server)

    assert isinstance(outcome, Exception)
    assert server.connections[0]._touched is True
    assert _pooled(engine).call_timeout == 9000
    assert len(server.connections) == 1


@pytest.mark.parametrize("fault", ["missing", "refused"])
def test_a_call_timeout_that_cannot_be_set_refuses_before_any_statement(fault: str, driver: str) -> None:
    server = _Server(timeout_fault=fault)

    outcome, ran = _outcome(_engine(server, driver), server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == []


# --- a connection that cannot be put back ---------------------------------------------------------------------------


# ported: OracleInsightServiceTests.refusesManualCommitSkipsImpostorServersAndQuarantinesUnrestorableConnection
def test_a_failed_rollback_discards_the_connection() -> None:
    server = _Server(fail={"ROLLBACK": ["ORA-00603"]})
    engine = _engine(server)

    outcome, _ran = _outcome(engine, server)

    assert "ORA-00603" in str(outcome)
    assert _pooled(engine) is not server.connections[0]


def test_a_failed_rollback_before_the_retry_discards_the_connection() -> None:
    server = _Server(fail={SET: ["ORA-01453"], "ROLLBACK": ["ORA-00603"]})
    engine = _engine(server)

    outcome, ran = _outcome(engine, server)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert _pooled(engine) is not server.connections[0]


def test_a_call_timeout_that_cannot_be_put_back_discards_the_connection() -> None:
    server = _Server(timeout=9000, timeout_fault="restore")
    engine = _engine(server)

    outcome, _ran = _outcome(engine, server)

    assert "DPY-3001" in str(outcome)
    assert _pooled(engine) is not server.connections[0]


@pytest.mark.parametrize(
    "fail",
    [{"ROLLBACK": ["ORA-00603"]}, {SET: ["ORA-01453"], "ROLLBACK": ["ORA-00603"]}],
    ids=["after the read", "before the retry"],
)
def test_a_failed_rollback_ends_the_session_of_a_driver_pool(fail: dict[str, list[str]], driver: str) -> None:
    server = _Server(timeout=9000, fail=copy.deepcopy(fail))  # the faults are used up
    pool = _DriverPool(server)

    outcome, _ran = _outcome(_engine(server, driver, poolclass=NullPool), server)

    assert isinstance(outcome, Exception)
    assert pool.free == []
    assert len(pool.dropped) == 1


def test_a_failed_rollback_gives_the_call_timeout_back_when_the_session_cannot_be_dropped(driver: str) -> None:
    server = _Server(timeout=9000, fail={"ROLLBACK": ["ORA-00603"]})
    pool = _DriverPool(server)
    engine = _engine(server, driver, poolclass=NullPool)

    def forget_the_pool(conn: Any) -> None:  # python-oracledb before 3.2 keeps no reference to it
        conn.connection.driver_connection._pool = None

    _outcome(engine, server, forget_the_pool)

    assert [c.call_timeout for c in pool.free] == [9000]


def test_a_call_timeout_that_cannot_be_put_back_ends_the_session_of_a_driver_pool(driver: str) -> None:
    server = _Server(timeout=9000, timeout_fault="restore")
    pool = _DriverPool(server)

    outcome, _ran = _outcome(_engine(server, driver, poolclass=NullPool), server)

    assert "DPY-3001" in str(outcome)
    assert pool.free == []
    assert len(pool.dropped) == 1


def test_an_invalidated_connection_gives_the_call_timeout_back() -> None:
    server = _Server(timeout=9000)
    pool = _DriverPool(server)

    _outcome(_engine(server, poolclass=NullPool), server, lambda c: c.invalidate())

    assert [c.call_timeout for c in pool.free] == [9000]


def test_a_driver_pool_gets_its_session_back_as_it_was(driver: str) -> None:
    server = _Server(timeout=9000)
    pool = _DriverPool(server)

    outcome, _ran = _outcome(_engine(server, driver, poolclass=NullPool), server)

    assert outcome == "1.1"
    assert [c.call_timeout for c in pool.free] == [9000]


def test_a_lost_connection_is_reported_as_the_read_met_it() -> None:
    server = _Server()
    engine = _engine(server)

    outcome, _ran = _outcome(engine, server, lambda c: c.exec_driver_sql(LOST))

    assert "DPY-4011" in str(outcome)
    assert len(server.connections) == 1  # nothing to put back: no new connection is opened for it
    assert _pooled(engine) is not server.connections[0]


def test_a_cancelled_read_discards_the_connection() -> None:
    server = _Server()
    engine = _engine(server, "oracledb_async")

    async def scenario() -> tuple[Any, _Connection]:
        started = asyncio.Event()
        server.slow = started.set
        read = lambda c: c.exec_driver_sql(SLOW)  # noqa: E731
        task = asyncio.create_task(sqla.run_db_read(engine, read, 5.0, read_only=True, oracle=True))
        waiting = asyncio.create_task(started.wait())
        await asyncio.wait({task, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        async with engine.connect() as conn:
            return outcome, (await conn.get_raw_connection()).driver_connection

    outcome, following = asyncio.run(scenario())

    assert isinstance(outcome, asyncio.CancelledError)
    assert following is not server.connections[0]
    assert following.call_timeout == 0


# --- who may read ---------------------------------------------------------------------------------------------------


def test_a_pool_that_shares_its_connection_is_refused() -> None:
    server = _Server()
    engine = _engine(server, poolclass=StaticPool)

    outcome, ran = _outcome(engine, server)

    assert _reason(outcome) == sqla.SHARED_CONNECTION_REFUSED
    assert ran == []
    assert server.log == []


def test_another_driver_is_refused_before_any_statement() -> None:
    server = _Server()

    outcome, ran = _outcome(_engine(server, "cx_oracle"), server)

    assert _reason(outcome) == readonly.ORACLE_DRIVER_REFUSED
    assert ran == []
    assert server.log == []


def test_the_switch_without_read_only_is_an_error_before_the_checkout(driver: str) -> None:
    server = _Server()
    engine = _engine(server, driver)
    ended: list[bool] = []

    try:
        done = lambda: ended.append(True)  # noqa: E731
        outcome: Any = asyncio.run(
            sqla.run_db_read(engine, lambda c: c.exec_driver_sql(INSERT), 5.0, oracle=True, done=done)
        )
    except Exception as exc:  # noqa: BLE001 - the assertion below names what came back
        outcome = exc

    assert isinstance(outcome, ValueError)
    assert server.connections == []
    assert ended == [True]


def test_oracle_is_refused_without_the_switch(driver: str) -> None:
    server = _Server()

    outcome, ran = _outcome(_engine(server, driver), server, oracle=False)

    assert _reason(outcome) == sqla.READ_ONLY_REFUSED
    assert ran == []
    assert server.log == []


def test_a_database_advisor_scan_sends_no_statement_to_oracle() -> None:
    server = _Server()
    engine = _engine(server)
    with engine.connect():
        server.log.clear()
    app = FastAPI()
    options: dict[str, Any] = {"enabled": "ON", "show_banner": False, "config_scan": False}
    handle = install(app, **options)
    handle.context.capture.engine_registry.add(engine)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    report = client.post("/sharpit/api/database-advisor/scan").json()

    assert sqla.READ_ONLY_REFUSED in str(report)
    assert server.log == []


def test_the_switch_changes_nothing_for_another_unknown_dialect() -> None:
    conn = SimpleNamespace(dialect=SimpleNamespace(name="mssql"), engine=None)

    with pytest.raises(sqla.ReadOnlyUnavailable) as refused:
        sqla.bounded_read_only(conn, lambda _c: None, 5.0, oracle=True)

    assert refused.value.reason == sqla.READ_ONLY_REFUSED
