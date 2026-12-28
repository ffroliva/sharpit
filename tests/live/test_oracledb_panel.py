"""The ``oracle`` panel against Oracle Database Free: what it reads, what it gives back, and what no fake can answer.

The accounts stand in ``sql/oracledb_users.sql`` and are created once per server, so these tests need a server of their
own and run in one process. A test that prints ``ANSWER`` records what the server said; ``-rP`` shows it.
"""

import asyncio
import dataclasses
import json
import secrets
import string
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import oracledb
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tests.engine.postgresql.fakes import FakeRegistry

from sharpit.engine import sqla
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.oracle import queries, sql_sessions
from sharpit.engine.collectors.oracle.service import read_oracle
from sharpit.engine.context import SharpitContext
from sharpit.engine.dbread import STATEMENT_TIMEOUT, ReadBudget
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqla import readonly
from sharpit.settings import load_settings

from .conftest import LiveServer

pytestmark = [pytest.mark.live, pytest.mark.needs_sqlalchemy]

USERS = Path(__file__).parent / "sql" / "oracledb_users.sql"
OWNER_SCHEMA = "ALTER SESSION SET CURRENT_SCHEMA = SHARPIT_OWNER"
SECTIONS = ["vital-signs", "sessions", "statements", "waits", "tables", "indexes", "storage", "settings"]
SLOW = "SELECT COUNT(*) FROM all_objects a, all_objects b, all_objects c WHERE a.object_id + b.object_id > c.object_id"
INSERT = "INSERT INTO sharpit_owner.tasks (id, note) VALUES (:id, 'x')"
APP_TIMEOUT = 41_000  # milliseconds: a value of the application's own, longer than sharpit's

OWNER_TABLES = (
    "CREATE TABLE customers (id NUMBER(19) PRIMARY KEY, email VARCHAR2(120) NOT NULL)",
    "CREATE TABLE orders (id NUMBER(19) PRIMARY KEY, customer_id NUMBER(19) NOT NULL, status VARCHAR2(32) NOT NULL,"
    " notes CLOB, CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers(id))",
    "CREATE INDEX ix_orders_customer ON orders(customer_id)",
    "CREATE INDEX ix_orders_unusable ON orders(status)",
    "ALTER INDEX ix_orders_unusable UNUSABLE",
    "INSERT INTO customers(id, email) VALUES (1, 'synthetic@example.test')",
    "INSERT INTO orders(id, customer_id, status, notes) VALUES (10, 1, 'PAID', 'synthetic-note')",
    "BEGIN DBMS_STATS.GATHER_TABLE_STATS(USER, 'CUSTOMERS'); END;",
    "BEGIN DBMS_STATS.GATHER_TABLE_STATS(USER, 'ORDERS'); END;",
    # after the statistics, so that ALL_TAB_MODIFICATIONS counts it
    "INSERT INTO orders(id, customer_id, status, notes) VALUES (11, 1, 'NEW', q'[O'Brien secret]')",
    "CREATE TABLE tasks (id NUMBER(19) PRIMARY KEY, note VARCHAR2(4000))",  # what the tests write to
    "INSERT INTO tasks(id, note) VALUES (1, 'first')",
    "GRANT SELECT ON customers TO sharpit_split",
    "GRANT SELECT ON orders TO sharpit_split",
    "GRANT SELECT ON customers TO sharpit_reader",
    "GRANT SELECT ON orders TO sharpit_reader",
)
TIER1_TABLES = (
    "CREATE TABLE tier1_items (id NUMBER(19) PRIMARY KEY, code VARCHAR2(40) NOT NULL)",
    "INSERT INTO tier1_items(id, code) VALUES (1, 'ITEM-1')",
    "BEGIN DBMS_STATS.GATHER_TABLE_STATS(USER, 'TIER1_ITEMS'); END;",
)


def answer(question: str, value: object) -> None:
    print(f"ANSWER | {question} | {value}")


class Login:
    """A connection of the driver itself, beside SQLAlchemy: what another client of the server does."""

    def __init__(self, connection: oracledb.Connection) -> None:
        self.connection = connection

    def do(self, sql: str, **binds: Any) -> list[tuple[Any, ...]]:
        with self.connection.cursor() as cursor:
            cursor.execute(sql, binds)
            return cursor.fetchall() if cursor.description else []

    def one(self, sql: str, **binds: Any) -> Any:
        return self.do(sql, **binds)[0][0]


@dataclasses.dataclass(frozen=True)
class Database:
    url: URL  # of SYSTEM

    @contextmanager
    def login(self, user: str, service: str = "FREEPDB1") -> Iterator[Login]:
        mode = oracledb.AUTH_MODE_SYSDBA if user == "sys" else oracledb.AUTH_MODE_DEFAULT
        with oracledb.connect(
            user=user,
            password=self.url.password,
            host=self.url.host,
            port=self.url.port,
            service_name=service,
            mode=mode,
        ) as connection:
            yield Login(connection)


@pytest.fixture(scope="module")
def database(live_servers: Callable[[str], LiveServer]) -> Database:
    """The server with its accounts and tables, once: a table that is seconds old can refuse a read (ORA-01466)."""
    found = Database(make_url(live_servers("oracledb").url))
    lines = [line for line in USERS.read_text(encoding="utf-8").splitlines() if not line.startswith("--")]
    with found.login("sys") as sys:
        for statement in " ".join(lines).replace("&password", str(found.url.password)).split(";"):
            if statement.strip():
                sys.do(statement)
    for user, statements in (("sharpit_owner", OWNER_TABLES), ("sharpit_tier1", TIER1_TABLES)):
        with found.login(user) as login:
            for statement in statements:
                login.do(statement)
            login.connection.commit()
    with found.login("sys") as sys:
        sys.do("BEGIN DBMS_STATS.FLUSH_DATABASE_MONITORING_INFO; END;")
    with found.login("sharpit_owner") as owner:
        deadline = time.monotonic() + 30
        while True:
            owner.do("SET TRANSACTION READ ONLY")
            try:
                for table in ("customers", "orders", "tasks"):
                    owner.do(f"SELECT COUNT(*) FROM {table}")
                break
            except oracledb.DatabaseError as error:
                if error.args[0].code != 1466 or time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
            finally:
                owner.connection.rollback()
    return found


class Checkout:
    """One connection of an engine's pool; an async one runs its statements in the test's event loop."""

    def __init__(self, engine: Any, run: Callable[[Any], Any]) -> None:
        self.engine, self.run = engine, run
        self.is_async = isinstance(engine, AsyncEngine)
        self.conn = run(self._open()) if self.is_async else engine.connect()

    async def _open(self) -> Any:
        return await self.engine.connect()

    def call[T](self, function: Callable[[sa.Connection], T]) -> T:
        return self.run(self.conn.run_sync(function)) if self.is_async else function(self.conn)

    def do(self, sql: str, **binds: Any) -> Any:
        def send(conn: sa.Connection) -> Any:
            result = conn.exec_driver_sql(sql, binds)
            return result.all() if result.returns_rows else None

        return self.call(send)

    def driver(self) -> Any:
        """python-oracledb's own connection."""
        return self.call(lambda conn: conn.connection.driver_connection)

    def commit(self) -> None:
        self.call(lambda conn: conn.commit())

    def __enter__(self) -> "Checkout":
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.is_async:
            self.run(self.conn.close())
        else:
            self.conn.close()


class App:
    """The engines of an application, and sharpit's reads of them, in one event loop."""

    def __init__(self, database: Database, run: Callable[[Any], Any], is_async: bool) -> None:
        self.database, self.run, self.is_async = database, run, is_async
        self.engines: list[Any] = []

    def engine(self, user: str, setup: str | None = None, service: str = "FREEPDB1", **options: Any) -> Any:
        url = self.database.url.set(
            drivername="oracle+oracledb_async" if self.is_async else "oracle+oracledb",
            username=user,
            query={"service_name": service},
        )
        options = {"pool_size": 2, "max_overflow": 0, **options}
        engine = create_async_engine(url, **options) if self.is_async else sa.create_engine(url, **options)

        @sa.event.listens_for(getattr(engine, "sync_engine", engine), "connect")
        def connected(dbapi: Any, record: Any) -> None:
            record.driver_connection.call_timeout = APP_TIMEOUT
            if setup:
                cursor = dbapi.cursor()
                cursor.execute(setup)
                cursor.close()

        self.engines.append(engine)
        return engine

    def checkout(self, engine: Any) -> Checkout:
        return Checkout(engine, self.run)

    def context(self, *engines: tuple[str, Any]) -> SharpitContext:
        activation = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())
        ctx = SharpitContext(load_settings({"config_scan": False}, {}), activation, None)  # type: ignore[arg-type]
        ctx.capture.engine_registry = FakeRegistry(  # type: ignore[assignment]
            *((name, getattr(engine, "sync_engine", engine)) for name, engine in engines)
        )
        return ctx

    def read(self, ctx: SharpitContext) -> Any:
        return self.run(read_oracle(ctx))

    def read_one(self, engine: Any) -> Any:
        return self.read(self.context(("orders", engine)))["dataSources"][0]

    def close(self) -> None:
        for engine in self.engines:
            if self.is_async:
                self.run(engine.dispose())
            else:
                engine.dispose()


@pytest.fixture(params=["sync", "async"])
def app(request: pytest.FixtureRequest, database: Database) -> Iterator[App]:
    with asyncio.Runner() as runner:
        made = App(database, runner.run, request.param == "async")
        try:
            yield made
        finally:
            made.close()


@pytest.fixture
def sync_app(database: Database) -> Iterator[App]:
    """For what the server answers alike to both dialects."""
    with asyncio.Runner() as runner:
        made = App(database, runner.run, False)
        try:
            yield made
        finally:
            made.close()


def _sections(source: Any) -> dict[str, Any]:
    return {section["id"]: section for section in source["sections"]}


def _named(rows: list[Any], key: str, name: str) -> Any:
    return next(row for row in rows if row[key] == name)


# --- BootUI's live tests ----------------------------------------------------------------------------------------------


# ported: OracleCollectorsLiveTests.tier2LeastPrivilegeReaderCollectsAllSectionsRedactsLiteralsComputesDeltasAndRestoresPoolState  # noqa: E501
def test_the_reader_collects_every_section_without_literals_and_compares_two_reads(app: App) -> None:
    with app.database.login("sharpit_owner") as owner:
        owner.do("SELECT status, notes FROM orders WHERE status = 'NEW' AND notes LIKE q'[O'Brien%]'")
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    ctx = app.context(("oracle-primary", engine))

    first = app.read(ctx)
    assert first["status"] in ("READ", "PARTIAL")
    assert len(first["dataSources"]) == 1
    source = first["dataSources"][0]
    for section in source["sections"]:
        answer(f"section {section['id']}", {key: section[key] for key in ("status", "reason", "rowCount", "truncated")})
    answer("capabilities", {known["source"]: known["readability"] for known in source["capabilities"]})
    assert source["schemaName"] == "SHARPIT_OWNER"
    assert source["sessionUser"] == "SHARPIT_READER"
    assert source["containerName"].upper() == "FREEPDB1"
    assert source["databaseRole"] == "PRIMARY"
    assert {key: section["status"] for key, section in _sections(source).items()} == dict.fromkeys(
        SECTIONS, "AVAILABLE"
    )

    assert source["vitalSigns"]
    assert source["timeModel"]
    probe = [session for session in source["sessions"] if session["bootUiProbe"]]
    assert len(probe) == 1
    assert probe[0]["openCursors"] is not None
    texts = [statement["sqlText"] for statement in source["statements"] if statement["sqlText"]]
    assert "SELECT status, notes FROM orders WHERE status = ? AND notes LIKE ?" in texts
    assert [text for text in texts if "O'Brien" in text or "NEW" in text] == []

    orders = _named(source["tables"], "tableName", "ORDERS")
    assert orders["segmentBytes"] is not None
    assert orders["lobBytes"] is not None
    assert orders["insertsSinceAnalyze"] == "1"
    assert _named(source["indexes"], "indexName", "IX_ORDERS_CUSTOMER")["supportsForeignKey"] is True
    assert _named(source["indexes"], "indexName", "IX_ORDERS_UNUSABLE")["status"] == "UNUSABLE"
    assert _named(source["tablespaces"], "tablespaceName", "USERS")
    assert _named(source["settings"], "name", "open_cursors")

    with app.checkout(engine) as work:
        work.do("SELECT id FROM orders WHERE id = 10")
    time.sleep(0.02)
    second = app.read(ctx)["dataSources"][0]
    assert second["changes"]


# ported: OracleCollectorsLiveTests.strictTier1AndSplitSchemaAccountsDegradeCleanlyWithoutFalseZeros
def test_an_account_without_grants_reads_its_own_tables_and_no_false_zeros(app: App) -> None:
    report = app.read(app.context(("tier1", app.engine("sharpit_tier1"))))
    assert report["status"] == "PARTIAL"
    source = report["dataSources"][0]
    sections = _sections(source)
    assert sections["sessions"]["status"] == "SKIPPED"
    assert "GRANT READ ON SYS.V_$SESSION" in sections["sessions"]["hint"]
    assert sections["statements"]["status"] == "SKIPPED"
    assert sections["waits"]["status"] == "SKIPPED"
    assert sections["tables"]["status"] == "AVAILABLE"
    assert _named(source["tables"], "tableName", "TIER1_ITEMS")["segmentBytes"] is not None
    assert sections["storage"]["status"] == "AVAILABLE"
    assert sections["storage"]["scope"] == "SCHEMA_QUOTA"
    assert _named(source["tablespaces"], "tablespaceName", "USERS")["quotaMaxBytes"] == str(10 * 1024 * 1024)


# ported: OracleCollectorsLiveTests.strictTier1AndSplitSchemaAccountsDegradeCleanlyWithoutFalseZeros
def test_an_account_in_another_schema_does_not_report_its_own_segments(app: App) -> None:
    source = app.read_one(app.engine("sharpit_split", OWNER_SCHEMA))
    sections = _sections(source)
    assert source["sessionUser"] == "SHARPIT_SPLIT"
    assert source["schemaName"] == "SHARPIT_OWNER"
    assert sections["tables"]["status"] == "AVAILABLE"
    assert "SESSION_USER differs from CURRENT_SCHEMA" in sections["tables"]["reason"]
    assert sections["storage"]["status"] == "SKIPPED"
    assert "SESSION_USER differs from CURRENT_SCHEMA" in sections["storage"]["reason"]


# ported: OracleCollectorsLiveTests.rootContainerConnectionScopesConIdWithoutDuplicatingMetrics
def test_a_connection_to_the_root_container_reports_each_metric_once(app: App) -> None:
    report = app.read(app.context(("cdb-root", app.engine("system", service="FREE"))))
    assert report["status"] in ("READ", "PARTIAL")
    source = report["dataSources"][0]
    assert source["containerId"] == "1"
    assert source["containerName"].upper() == "CDB$ROOT"
    ids = [metric["id"] for metric in source["vitalSigns"]]
    assert ids
    assert sorted(set(ids)) == sorted(ids)


# --- the read-only transaction and what the application gets back -----------------------------------------------------


def _insert_below_the_guard(conn: Any) -> int:
    """Past SQLAlchemy and sharpit's check of the statement, so that the server decides."""
    cursor = conn.connection.cursor()
    cursor.execute(INSERT, {"id": 900})
    return cursor.rowcount


async def _guarded(engine: Any, function: Callable[[Any], Any], budget: float = 5.0) -> Any:
    return await sqla.run_db_read(engine, function, budget, wall_timeout=60, read_only=True, oracle=True)


def test_the_server_refuses_an_insert_inside_the_read_and_takes_it_outside(app: App) -> None:
    engine = app.engine("sharpit_owner")
    with pytest.raises(oracledb.DatabaseError) as refused:
        app.run(_guarded(engine, _insert_below_the_guard))
    assert refused.value.args[0].code == 1456
    with app.checkout(engine) as work:
        assert work.call(_insert_below_the_guard) == 1  # rolled back with the checkout


def test_without_the_read_only_statement_the_insert_runs(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readonly, "_SET_READ_ONLY", "SET TRANSACTION READ WRITE")
    assert app.run(_guarded(app.engine("sharpit_owner"), _insert_below_the_guard)) == 1


def test_the_transaction_and_the_connections_of_the_application_survive_a_read(app: App) -> None:
    engine = app.engine("sharpit_owner")
    with app.checkout(engine) as work:
        work.do(INSERT, id=100)
        source = app.read_one(engine)  # takes the second and last connection
        assert source["status"] in ("READ", "PARTIAL")
        work.do(INSERT, id=101)
        work.commit()
    with app.checkout(engine) as one, app.checkout(engine) as other:
        assert one.do("SELECT id FROM tasks WHERE id IN (100, 101) ORDER BY id") == [(100,), (101,)]
        assert one.driver().call_timeout == APP_TIMEOUT
        assert other.driver().call_timeout == APP_TIMEOUT
        one.do("DELETE FROM tasks WHERE id = 100")
        other.do("DELETE FROM tasks WHERE id = 101")
        one.commit()
        other.commit()
        assert one.do("SELECT COUNT(*) FROM tasks WHERE id >= 100") == [(0,)]


def test_a_read_that_times_out_gives_the_same_connection_back_in_order(app: App) -> None:
    engine = app.engine("sharpit_owner", pool_size=1)
    identity = "SELECT SYS_CONTEXT('USERENV', 'SID') || ',' || SYS_CONTEXT('USERENV', 'SESSIONID') FROM dual"
    with app.checkout(engine) as work:
        before = work.do(identity)
        driver = work.driver()
    started = time.monotonic()
    with pytest.raises(DBAPIError) as ended:
        app.run(_guarded(engine, lambda conn: conn.exec_driver_sql(SLOW).scalar(), 1.0))
    answer("Q9 the error of a timeout", f"{readonly.oracle_code(ended.value)} after {time.monotonic() - started:.1f} s")
    answer("Q9 SQLAlchemy invalidated the connection", ended.value.connection_invalidated)
    assert readonly.oracle_code(ended.value) == "DPY-4024"
    with app.checkout(engine) as work:
        answer("Q9 same driver connection, same session", (work.driver() is driver, work.do(identity) == before))
        assert work.driver().call_timeout == APP_TIMEOUT
        work.do(INSERT, id=102)  # no read-only transaction is left
        assert work.do("SELECT id FROM tasks WHERE id = 102") == [(102,)]


# --- secrets ----------------------------------------------------------------------------------------------------------


def _letters() -> str:
    """A secret without a shape that a masker could know."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(16))


def _expose(ctx: SharpitContext, exposure: Exposure, enabled: bool) -> None:
    ctx.settings = dataclasses.replace(ctx.settings, expose_values=exposure)
    ctx.masker = Masker(exposure, enabled)


HELD = "SELECT COUNT(*) FROM v$sqlstats WHERE INSTR(sql_text, :secret) > 0"


def test_no_secret_of_another_session_stands_in_the_report(app: App) -> None:
    database = app.database
    literal, password, token = _letters(), _letters(), "gh" + "p_" + secrets.token_hex(18)
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    with database.login("sys") as sys, database.login("sharpit_owner") as owner:
        try:
            owner.do(f"SELECT status FROM orders WHERE status = '{literal}'")
            owner.do(f'ALTER USER sharpit_owner IDENTIFIED BY "{password}"')
            owner.connection.client_identifier = token
            owner.do("SELECT 1 FROM dual")  # the driver sends the identifier with the next round trip
            assert sys.one(HELD, secret=literal) >= 1
            assert sys.one("SELECT COUNT(*) FROM v$session WHERE client_identifier = :secret", secret=token) == 1
            answer("the server keeps the password of an ALTER USER in SQL_TEXT", sys.one(HELD, secret=password))
            ctx = app.context(("orders", engine))
            planted = {"literal": literal, "password": password, "client identifier": token}
            for exposure, enabled in ((Exposure.MASKED, True), (Exposure.METADATA_ONLY, True), (Exposure.FULL, False)):
                _expose(ctx, exposure, enabled)
                report = app.read(ctx)
                assert report["dataSources"][0]["statements"]
                shown = json.dumps(report)
                leaked = [kind for kind, secret in planted.items() if secret in shown]
                # FULL shows what a client says of itself, as BootUI does
                assert leaked == (["client identifier"] if exposure is Exposure.FULL else []), exposure
        finally:
            sys.do(f'ALTER USER sharpit_owner IDENTIFIED BY "{database.url.password}"')


# --- what no fake can answer ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sign", ["x", "é", "€", "😀"], ids=["1-byte", "2-bytes", "3-bytes", "4-bytes"])
def test_where_the_server_cuts_a_long_statement(sync_app: App, sign: str) -> None:
    answers: list[str] = []
    tags: list[str] = []
    with sync_app.database.login("sharpit_owner") as owner, sync_app.database.login("sys") as sys:
        for shift in range(len(sign.encode())):
            tag = _letters()
            tags.append(tag)
            owner.do(f"SELECT id FROM tasks {tag} WHERE note = '{'a' * shift}{sign * 1100}'")
            raw = sys.one(
                "SELECT UTL_RAW.CAST_TO_RAW(sql_text) FROM v$sqlstats WHERE INSTR(sql_text, :tag) > 0", tag=tag
            )
            try:
                text = sys.one("SELECT sql_text FROM v$sqlstats WHERE INSTR(sql_text, :tag) > 0", tag=tag)
                decoded = f"{len(text)} characters, last {text[-2:]!r}"
            except UnicodeDecodeError as error:
                decoded = f"UnicodeDecodeError: {error.reason}"
            answers.append(f"shift {shift}: {len(raw)} bytes, last bytes {raw[-4:].hex()}, driver: {decoded}")
    for line in answers:
        answer(f"Q1 {sign!r}", line)
    source = sync_app.read_one(sync_app.engine("sharpit_reader", OWNER_SCHEMA))
    section = _sections(source)["statements"]
    answer(f"Q1 {sign!r} the panel's section", (section["status"], section["reason"], section["rowCount"]))
    texts = [statement["sqlText"] for statement in source["statements"] if statement["sqlText"]]
    assert [text for text in texts if any(tag in text for tag in tags)] == []


def test_the_marker_stays_in_the_text_and_leaves_sharpits_statements_out(sync_app: App) -> None:
    engine = sync_app.engine("sharpit_reader", OWNER_SCHEMA)
    sync_app.read_one(engine)
    listed = {statement["sqlId"] for statement in sync_app.read_one(engine)["statements"]}
    with sync_app.database.login("sys") as sys:
        own = {row[0] for row in sys.do("SELECT sql_id FROM v$sqlstats WHERE sql_text LIKE '/* sharpit:oracle */%'")}
        answer("Q2 texts that begin with the marker", len(own))
    assert own
    assert listed
    assert listed & own == set()


def test_a_wait_for_a_row_lock_and_the_idle_session_after_it(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    database = app.database
    update = "UPDATE tasks SET note = :note WHERE id = 1"
    sid = "SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual"
    with (
        database.login("sharpit_owner") as holder,
        database.login("sharpit_owner") as waiter,
        database.login("sys") as sys,
    ):
        held, waits = holder.one(sid), waiter.one(sid)
        row = "SELECT event, wait_class, row_wait_obj# FROM v$session WHERE sid = :sid"
        answer("Q3 before the wait", sys.do(row, sid=waits))
        holder.do(update, note="holder")
        blocked = threading.Thread(target=waiter.do, args=(update,), kwargs={"note": "waiter"})
        blocked.start()
        try:
            deadline = time.monotonic() + 20
            while "row lock" not in sys.one("SELECT event FROM v$session WHERE sid = :sid", sid=waits):
                assert time.monotonic() < deadline
                time.sleep(0.05)
            answer("Q3 during the wait", sys.do(row, sid=waits))
            during = app.read_one(engine)
        finally:
            holder.connection.rollback()
            blocked.join(20)
        waiter.connection.rollback()
        answer("Q3 idle after the wait", sys.do(row, sid=waits))
        after = _named(app.read_one(engine)["sessions"], "sid", str(waits))
    session = _named(during["sessions"], "sid", str(waits))
    answer("Q3 the panel during the wait", {k: session[k] for k in ("event", "waitedObjectName", "blockingSid")})
    answer("Q3 the panel after the wait", {k: after[k] for k in ("event", "waitClass", "waitedObjectName")})
    assert session["waitedObjectName"] == "TASKS"
    assert session["blockingSid"] == str(held)
    assert {lock["sid"] for lock in during["lockWaits"]} >= {str(held), str(waits)}


def test_an_open_transaction_is_found_by_its_address(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    with app.database.login("sharpit_owner") as owner, app.database.login("sys") as sys:
        owner.do("UPDATE tasks SET note = 'open' WHERE id = 1")
        sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        time.sleep(2)
        row = sys.do("SELECT s.taddr, t.addr FROM v$session s, v$transaction t WHERE s.sid = :sid", sid=sid)
        answer("Q4 TADDR, ADDR", row)
        session = _named(app.read_one(engine)["sessions"], "sid", str(sid))
        owner.connection.rollback()
    keys = ("transactionStatus", "transactionAgeSeconds", "undoBlocks", "undoRecords")
    answer("Q4 the panel", {key: session[key] for key in keys})
    assert session["transactionStatus"] == "ACTIVE"
    assert 1 <= session["transactionAgeSeconds"] <= 60
    assert session["undoRecords"] == "1"


def _code(login: Login, sql: str) -> int:
    with pytest.raises(oracledb.DatabaseError) as refused:
        login.do(sql)
    return refused.value.args[0].code


def test_a_missing_grant_leads_to_the_next_source_of_statements(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    literal = _letters()
    with app.database.login("sharpit_tier1") as tier1:
        for name in ("SYS.V_$SESSION", "SYS.V_$SQL", "SYS.DBA_SEGMENTS", "SYS.V_$NO_SUCH_VIEW", "sharpit_owner.orders"):
            answer(f"Q5 {name} without a grant", _code(tier1, f"SELECT 1 FROM {name}"))
    with app.database.login("sys") as sys, app.database.login("sharpit_owner") as owner:
        owner.do(f"SELECT status FROM orders WHERE status = '{literal}'")
        try:
            sys.do("REVOKE READ ON SYS.V_$SQL FROM sharpit_reader")
            area = app.read_one(engine)
            sys.do("REVOKE READ ON SYS.V_$SQLAREA FROM sharpit_reader")
            whole = app.read_one(engine)
        finally:
            sys.do("GRANT READ ON SYS.V_$SQL TO sharpit_reader")
            sys.do("GRANT READ ON SYS.V_$SQLAREA TO sharpit_reader")
    for name, source in (("V_$SQL", area), ("V_$SQL and V_$SQLAREA", whole)):
        section = _sections(source)["statements"]
        answer(f"Q5 without {name}", {k: section[k] for k in ("status", "scope", "reason", "rowCount")})
        assert section["status"] == "AVAILABLE"
        assert literal not in json.dumps(source)
    assert _sections(area)["statements"]["scope"] == "SELECTED_SCHEMA"
    assert "SELECT status FROM orders WHERE status = ?" in [row["sqlText"] for row in area["statements"]]
    assert _sections(whole)["statements"]["scope"] == "CONTAINER"
    assert {row["sqlText"] for row in whole["statements"]} == {None}


def test_a_statement_has_one_row_and_its_exact_signature(app: App) -> None:
    tag = _letters()
    with app.database.login("sharpit_owner") as owner, app.database.login("sys") as sys:
        statement = f"SELECT id FROM orders {tag} WHERE id = 10"
        owner.do(statement)
        owner.do("ALTER SESSION SET optimizer_index_cost_adj = 10000")
        owner.do(statement)
        plans = "SELECT COUNT(*), COUNT(DISTINCT plan_hash_value) FROM v$sql WHERE INSTR(sql_text, :tag) > 0"
        answer("Q6 cursors and plans of one statement in V$SQL", sys.do(plans, tag=tag))
        answer("Q6 its rows in V$SQLSTATS", sys.do(plans.replace("v$sql", "v$sqlstats"), tag=tag))
        twice = "SELECT COUNT(*) FROM (SELECT sql_id FROM v$sqlstats GROUP BY sql_id, con_id HAVING COUNT(*) > 1)"
        answer("Q6 statements with several rows in V$SQLSTATS", sys.one(twice))
        exact = dict(sys.do("SELECT sql_id, TO_CHAR(force_matching_signature) FROM v$sqlstats"))
        source = app.read_one(app.engine("sharpit_reader", OWNER_SCHEMA))
    shown = {row["sqlId"]: row["forceMatchingSignature"] for row in source["statements"]}
    longest = [signature for signature in shown.values() if signature is not None and len(signature) == 20]
    answer("Q6 signatures of 20 digits in the report", f"{len(longest)} of {len(shown)}")
    assert longest
    assert {key: value for key, value in shown.items() if exact.get(key, value) != value} == {}
    assert len(shown) == len(source["statements"])


class _Recording(oracledb.Connection):
    sent: list[str] = []  # noqa: RUF012 - one list for the one test that uses it

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        sent = self.sent

        class Cursor(oracledb.Cursor):
            def execute(self, statement: str | None, *rest: Any, **named: Any) -> Any:
                sent.append(" ".join(str(statement).split()))
                return super().execute(statement, *rest, **named)

        return Cursor(self, *args, **kwargs)


def test_what_goes_out_on_the_first_connection_of_an_engine(sync_app: App) -> None:
    _Recording.sent.clear()
    engine = sync_app.engine("sharpit_reader", connect_args={"conn_class": _Recording})
    assert sync_app.read_one(engine)["status"] in ("READ", "PARTIAL")
    first = _Recording.sent.index(readonly._SET_READ_ONLY)
    for statement in _Recording.sent[:first]:
        answer("Q8 before the read-only transaction", statement)
    _Recording.sent.clear()
    sync_app.read_one(engine)
    assert _Recording.sent[0] == readonly._SET_READ_ONLY


def test_the_run_time_of_the_two_widest_queries(sync_app: App) -> None:
    with sync_app.database.login("sharpit_split") as other, sync_app.database.login("sys") as sys:
        for number in range(2000):
            other.do(f"SELECT {number} FROM dual")
        answer("Q7 statements in V$SQLSTATS", sys.one("SELECT COUNT(*) FROM v$sqlstats"))
    engine = sync_app.engine("sharpit_reader", OWNER_SCHEMA)
    took: dict[str, list[float]] = {}

    def measure(conn: Any) -> None:
        for name, sql, binds in (
            ("V$LOCK", sql_sessions.CONTENDING_LOCKS, {}),
            ("EXISTS V$SQL", sql_sessions.STATEMENTS_SCHEMA_SCOPED, {"schema": "SHARPIT_OWNER"}),
        ):
            for _ in range(5):
                started = time.perf_counter()
                queries.read(conn, sql, binds, 100, ReadBudget.start(60))
                took.setdefault(name, []).append(round((time.perf_counter() - started) * 1000, 1))

    sync_app.run(_guarded(engine, measure))
    answer("Q7 milliseconds", took)
    assert max(sum(took.values(), [])) < STATEMENT_TIMEOUT * 1000


def _reopen(database: Database, zone: str, at: str) -> None:
    """Give FREEPDB1 a time zone of its own, and let SYSDATE follow it or not; both need the container reopened."""
    with database.login("sys") as sys:
        sys.do(f"ALTER DATABASE SET TIME_ZONE = '{zone}'")
        sys.do(f"ALTER SYSTEM SET TIME_AT_DBTIMEZONE = {at} SCOPE = SPFILE")
    with database.login("sys", "FREE") as root:
        root.do("ALTER PLUGGABLE DATABASE FREEPDB1 CLOSE IMMEDIATE")
        root.do("ALTER PLUGGABLE DATABASE FREEPDB1 OPEN")
    deadline = time.monotonic() + 60
    while True:  # the service comes back a moment after the container
        try:
            with database.login("sharpit_owner"):
                return
        except oracledb.DatabaseError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def test_the_age_of_a_transaction_in_a_container_with_another_time_zone(sync_app: App) -> None:
    """The last test: it closes the container under every other connection."""
    database = sync_app.database
    try:
        _reopen(database, "+05:30", "DATABASE")
        with database.login("sharpit_owner") as owner:
            answer(
                "Q4 DBTIMEZONE, SYSDATE, SYSTIMESTAMP", owner.do("SELECT DBTIMEZONE, SYSDATE, SYSTIMESTAMP FROM dual")
            )
            owner.do("UPDATE tasks SET note = 'zone' WHERE id = 1")
            sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
            with database.login("sys") as sys:
                answer("Q4 START_DATE, SYSDATE", sys.do("SELECT start_date, SYSDATE FROM v$transaction"))
            time.sleep(2)
            source = sync_app.read_one(sync_app.engine("sharpit_reader", OWNER_SCHEMA))
            session = _named(source["sessions"], "sid", str(sid))
            answer("Q4 the age in the panel", session["transactionAgeSeconds"])
            owner.connection.rollback()
        assert session["transactionStatus"] == "ACTIVE"
    finally:
        _reopen(database, "+00:00", "OFF")
