"""The ``oracle`` panel against Oracle Database Free: what it reads, what it gives back, and what no fake can answer.

The accounts stand in ``sql/oracledb_users.sql`` and are created once per server, so these tests need a server of their
own and run in one process. A test that prints ``ANSWER`` records what the server said; ``-rP`` shows it.
"""

import asyncio
import dataclasses
import json
import re
import secrets
import string
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import oracledb
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tests.engine.postgresql.fakes import FakeRegistry

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.oracle import queries, sql_sessions
from sharpit.engine.collectors.oracle.service import read_oracle
from sharpit.engine.context import SharpitContext
from sharpit.engine.dbread import STATEMENT_TIMEOUT, ReadBudget
from sharpit.engine.masking import MASK, Exposure, Masker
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


# --- the panel in an application --------------------------------------------------------------------------------------

UNPUBLISHED = ("sqlFullText", "otherXml", "fileName", "hostName")  # OracleReportContract: what no answer may hold


@contextmanager
def _served(engine: Any, **options: Any) -> Iterator[tuple[TestClient, Any]]:
    """A FastAPI application that reads its orders and has sharpit; it owns ``engine`` and its event loop."""
    query = sa.text("SELECT id FROM orders WHERE status = 'PAID'")
    is_async = isinstance(engine, AsyncEngine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        if is_async:
            await engine.dispose()

    api = FastAPI(lifespan=lifespan)

    async def orders_async() -> list[int]:
        async with engine.connect() as conn:
            return list((await conn.execute(query)).scalars())

    def orders_sync() -> list[int]:
        with engine.connect() as conn:
            return list(conn.execute(query).scalars())

    api.get("/orders")(orders_async if is_async else orders_sync)
    defaults: dict[str, Any] = {"enabled": "ON", "show_banner": False, "config_scan": False, "mcp_enabled": "ON"}
    handle = install(api, engines=[engine], **defaults | options)
    with TestClient(api, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/orders").json() == [10]
        yield client, handle.context


def _mcp(client: TestClient, name: str) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}
    return client.post("/sharpit/api/mcp", json=body).json()


# ported: OracleHttpLiveTests.genuineOracleHasTheSameContractThroughEverySpringTransport
def test_an_application_serves_one_read_over_http_mcp_and_the_command_line(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    borrowed: list[object] = []
    sa.event.listen(getattr(engine, "sync_engine", engine), "checkout", lambda *args: borrowed.append(args[0]))
    url, tools = "/sharpit/api/oracle", "/sharpit/api/cli/tools/"
    with _served(engine) as (client, ctx):
        borrowed.clear()
        panel = _named(client.get("/sharpit/api/panels").json()["panels"], "id", "oracle")
        assert panel["available"] is True
        before = client.get(url)
        assert before.json()["status"] == "NOT_READ"
        assert before.json()["dataSources"] == []
        crossed = client.post(f"{url}/read", headers={"Sec-Fetch-Site": "cross-site"})
        assert crossed.status_code == 403
        assert client.get(url).json() == before.json()
        assert borrowed == []

        read = client.post(f"{url}/read")
        report = read.json()
        answer("the read over HTTP", {key: report[key] for key in ("status", "message", "limitations", "diagnostics")})
        assert read.status_code == 200
        assert report["status"] in ("READ", "PARTIAL")
        assert len(report["dataSources"]) == 1
        assert {key: section["status"] for key, section in _sections(report["dataSources"][0]).items()} == (
            dict.fromkeys(SECTIONS, "AVAILABLE")
        )
        assert len(borrowed) == 1
        assert client.get(url).json() == report
        assert client.post(f"{tools}get_oracle_report", json={}).json() == report
        assert json.loads(_mcp(client, "get_oracle_report")["result"]["content"][0]["text"]) == report
        assert "Unknown tool" in json.dumps(_mcp(client, "oracle_read"))
        assert [name for name in UNPUBLISHED if f'"{name}"' in read.text] == []
        assert "'PAID'" not in read.text
        assert len(borrowed) == 1

        summary = client.post(f"{tools}oracle_read", json={}).json()
        cached = client.get(url).json()
        assert summary["reportTool"] == "get_oracle_report"
        assert {key: summary[key] for key in ("status", "readAt", "dataSourcesRead", "truncated")} == {
            key: cached[key] for key in ("status", "readAt", "dataSourcesRead", "truncated")
        }
        assert summary["dataSourcesRead"] == 1
        assert len(borrowed) == 2

        _expose(ctx, Exposure.METADATA_ONLY, True)
        assert client.get(url).json()["status"] == "NOT_READ"
        assert client.get("/orders").json() == [10]


def test_an_application_with_a_read_only_or_disabled_panel_never_asks_the_server(app: App) -> None:
    refused: list[object] = []
    for panel, report in (({"read_only": True}, 200), ({"enabled": False}, 403)):
        engine = app.engine("sharpit_reader", OWNER_SCHEMA)
        with _served(engine, panels={"oracle": panel}) as (client, _ctx):
            sa.event.listen(getattr(engine, "sync_engine", engine), "checkout", lambda *args: refused.append(args[0]))
            assert client.get("/sharpit/api/oracle").status_code == report
            assert client.post("/sharpit/api/oracle/read").status_code == 403
            assert client.post("/sharpit/api/cli/tools/get_oracle_report", json={}).status_code == report
            assert client.post("/sharpit/api/cli/tools/oracle_read", json={}).status_code == 403
    assert refused == []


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
    attempt = _guarded(engine, _insert_below_the_guard)
    with pytest.raises(oracledb.DatabaseError) as refused:
        app.run(attempt)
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
    own = 37_000  # not the value that the listener gives a new connection
    with app.checkout(engine) as work:
        before = work.do(identity)
        driver = work.driver()
        driver.call_timeout = own
    slow = _guarded(engine, lambda conn: conn.exec_driver_sql(SLOW).scalar(), 1.0)
    started = time.monotonic()
    with pytest.raises(DBAPIError) as ended:
        app.run(slow)
    answer("Q9 the error of a timeout", f"{readonly.oracle_code(ended.value)} after {time.monotonic() - started:.1f} s")
    answer("Q9 SQLAlchemy invalidated the connection", ended.value.connection_invalidated)
    assert readonly.oracle_code(ended.value) == "DPY-4024"
    with app.checkout(engine) as work:
        assert work.driver() is driver
        assert work.do(identity) == before
        assert work.driver().call_timeout == own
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
    held = _letters()  # a password that the server keeps, because it stands in a block
    find = "SELECT sql_id FROM v$sqlstats WHERE INSTR(sql_text, :secret) > 0"
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    with database.login("sys") as sys, database.login("sharpit_owner") as owner:
        try:
            owner.do(f"SELECT status FROM orders WHERE status = '{literal}'")
            owner.do(f'ALTER USER sharpit_owner IDENTIFIED BY "{password}"')
            change = f'ALTER USER sharpit_owner IDENTIFIED BY "{held}"'
            owner.do(f"BEGIN EXECUTE IMMEDIATE '{change}'; END;")
            owner.connection.client_identifier = token
            owner.do("SELECT 1 FROM dual")  # the driver sends the identifier with the next round trip
            assert sys.one(HELD, secret=literal) >= 1
            assert sys.one("SELECT COUNT(*) FROM v$session WHERE client_identifier = :secret", secret=token) == 1
            blocks = [row[0] for row in sys.do(find, secret=held)]
            assert blocks
            listed = {sys.one(find, secret=literal), *blocks}
            kept = sys.do("SELECT sql_text FROM v$sqlstats WHERE UPPER(sql_text) LIKE '%IDENTIFIED BY%'")
            # what the server keeps of it; every quoted name is taken out before it is printed
            answer("texts with IDENTIFIED BY in V$SQLSTATS", {re.sub('"[^"]*"', '"<name>"', text) for (text,) in kept})
            assert sys.one(HELD, secret=password) == 0
            ctx = app.context(("orders", engine))
            planted = {"literal": literal, "password": password, "held": held, "client identifier": token}
            for exposure, enabled in ((Exposure.MASKED, True), (Exposure.METADATA_ONLY, True), (Exposure.FULL, False)):
                _expose(ctx, exposure, enabled)
                report = app.read(ctx)
                assert listed <= {row["sqlId"] for row in report["dataSources"][0]["statements"]}
                shown = json.dumps(report)
                leaked = [kind for kind, secret in planted.items() if secret in shown]
                # FULL shows what a client says of itself, as BootUI does
                assert leaked == (["client identifier"] if exposure is Exposure.FULL else []), exposure
        finally:
            sys.do(f'ALTER USER sharpit_owner IDENTIFIED BY "{database.url.password}"')


# --- what no fake can answer ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sign", ["x", "é", "€", "😀"], ids=["1-byte", "2-bytes", "3-bytes", "4-bytes"])
def test_a_long_statement_is_cut_by_its_bytes_and_keeps_its_numbers(app: App, sign: str) -> None:
    size = len(sign.encode())
    ids: list[str] = []
    whole: list[bool] = []
    with app.database.login("sharpit_owner") as owner, app.database.login("sys") as sys:
        for shift in range(size):
            tag = _letters()
            owner.do(f"SELECT id FROM tasks {tag} WHERE note = '{'a' * shift}{sign * (3000 // size)}'")
            sql_id, raw = sys.do(
                "SELECT sql_id, UTL_RAW.CAST_TO_RAW(sql_text) FROM v$sqlstats WHERE INSTR(sql_text, :tag) > 0", tag=tag
            )[0]
            assert len(raw) == 1000
            ids.append(sql_id)
            whole.append(raw.endswith(sign.encode()))
    assert whole.count(True) == 1  # every other one ends inside a character
    source = app.read_one(app.engine("sharpit_reader", OWNER_SCHEMA))
    section = _sections(source)["statements"]
    shown = {statement["sqlId"]: statement for statement in source["statements"]}
    assert [shown[sql_id]["executions"] for sql_id in ids] == ["1"] * size
    assert [shown[sql_id]["sqlText"] for sql_id in ids] == [None] * size  # each ends in an open literal
    assert section["status"] == "AVAILABLE"
    if size > 1:
        assert section["reason"] == queries.DECODED_IN_PART


def test_a_client_name_that_the_server_cut_is_hidden_and_the_other_sessions_stay(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    names = ("module", "action")
    with app.database.login("sharpit_owner") as owner, app.database.login("sys") as sys:
        for name in names:
            setattr(owner.connection, name, "a" + "é" * 100)
        owner.do("SELECT 1 FROM dual")
        sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        kept = "a" + "é" * 31 + "?"  # 64 bytes: the server puts the sign for the half of a character
        for name in names:
            raw = sys.one(f"SELECT UTL_RAW.CAST_TO_RAW({name}) FROM v$session WHERE sid = :sid", sid=sid)
            assert raw == kept.encode()
        source = app.read_one(engine)
    session = _named(source["sessions"], "sid", str(sid))
    assert [session[name] for name in names] == [MASK, MASK]
    assert _sections(source)["sessions"]["status"] == "AVAILABLE"
    assert "is withheld" in _sections(source)["sessions"]["reason"]
    assert [one for one in source["sessions"] if one["bootUiProbe"]]


@pytest.mark.parametrize(("exposure", "enabled"), [(Exposure.MASKED, True), (Exposure.FULL, False)])
def test_an_address_that_lost_its_end_shows_no_password(sync_app: App, exposure: Exposure, enabled: bool) -> None:
    url, secret = sync_app.database.url, "".join(_letters() for _ in range(8))
    address = f"postgresql://reporting:{secret}@db/x"
    login = {"user": "sharpit_owner", "password": url.password, "host": url.host, "port": url.port}
    names = ("module", "action", "program", "machine")
    with (
        oracledb.connect(**login, service_name="FREEPDB1", program=address, machine=address) as connection,
        sync_app.database.login("sys") as sys,
    ):
        client = Login(connection)
        connection.module = connection.action = address
        client.do("SELECT 1 FROM dual")
        sid = client.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        raw = sys.do(f"SELECT {', '.join(names)} FROM v$session WHERE sid = :sid", sid=sid)[0]
        kept = {name: len(value.encode()) for name, value in zip(names, raw, strict=True)}
        assert kept == {"module": 64, "action": 64, "program": 84, "machine": 64}
        assert all(value.startswith(address[:40]) and "@" not in value for value in raw)
        ctx = sync_app.context(("orders", sync_app.engine("sharpit_reader", OWNER_SCHEMA)))
        _expose(ctx, exposure, enabled)
        source = sync_app.read(ctx)["dataSources"][0]
    session = _named(source["sessions"], "sid", str(sid))
    assert [session[name] for name in names] == [MASK] * 4
    assert secret[:8] not in json.dumps(source)


def test_the_server_refuses_a_client_identifier_that_it_would_have_to_cut(sync_app: App) -> None:
    said = "c" * 64
    with sync_app.database.login("sharpit_owner") as owner:
        assert _code(owner, "BEGIN DBMS_SESSION.SET_IDENTIFIER(RPAD('c', 65, 'c')); END;") == 28264
        owner.connection.client_identifier = said
        sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        source = sync_app.read_one(sync_app.engine("sharpit_reader", OWNER_SCHEMA))
        assert _named(source["sessions"], "sid", str(sid))["clientIdentifier"] == said
    for longer in (said + "c", "é" * 33):  # 65 characters, and 33 of 66 bytes
        with sync_app.database.login("sharpit_owner") as owner, sync_app.database.login("sys") as sys:
            sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
            owner.connection.client_identifier = longer
            try:
                owner.do("SELECT 1 FROM dual")
                code = 0
            except oracledb.DatabaseError as refused:
                code = refused.args[0].code
            kept = sys.one("SELECT client_identifier FROM v$session WHERE sid = :sid", sid=sid)
            answer(f"Q11 {len(longer)} characters: the code, and the bytes kept", (code, len((kept or "").encode())))
            assert (code, kept) == (28264, None)


@pytest.mark.parametrize("start", ["C:/", "job"], ids=["a path", "no path"])
def test_a_program_that_its_column_cut_is_hidden(sync_app: App, start: str) -> None:
    url = sync_app.database.url
    program = start + "p" * 200  # the driver takes ASCII only
    login = {"user": "sharpit_owner", "password": url.password, "host": url.host, "port": url.port}
    with (
        oracledb.connect(**login, service_name="FREEPDB1", program=program) as connection,
        sync_app.database.login("sys") as sys,
    ):
        sid = Login(connection).one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        raw = sys.one("SELECT UTL_RAW.CAST_TO_RAW(program) FROM v$session WHERE sid = :sid", sid=sid)
        session = _named(
            sync_app.read_one(sync_app.engine("sharpit_reader", OWNER_SCHEMA))["sessions"], "sid", str(sid)
        )
    assert len(raw) == 84
    assert session["program"] == MASK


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


@pytest.mark.parametrize(
    ("table", "seen"), [("orders", "ORDERS"), ("tasks", None)], ids=["with a grant on the table", "without one"]
)
def test_a_wait_for_a_row_lock_and_the_idle_session_after_it(app: App, table: str, seen: str | None) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    database = app.database
    update = f"UPDATE {table} SET id = id WHERE id IN (1, 10)"
    sid = "SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual"
    waited = "SELECT row_wait_obj# FROM v$session WHERE sid = :sid"
    with (
        database.login("sharpit_owner") as holder,
        database.login("sharpit_owner") as waiter,
        database.login("sys") as sys,
    ):
        held, waits = holder.one(sid), waiter.one(sid)
        number = sys.one(
            "SELECT object_id FROM dba_objects WHERE owner = 'SHARPIT_OWNER' AND object_name = UPPER(:name)", name=table
        )
        holder.do(update)
        blocked = threading.Thread(target=waiter.do, args=(update,))
        blocked.start()
        try:
            deadline = time.monotonic() + 20
            while "row lock" not in sys.one("SELECT event FROM v$session WHERE sid = :sid", sid=waits):
                assert time.monotonic() < deadline
                time.sleep(0.05)
            assert sys.one(waited, sid=waits) == number
            during = app.read_one(engine)
        finally:
            holder.connection.rollback()
            blocked.join(20)
        waiter.connection.rollback()
        assert sys.one(waited, sid=waits) == -1  # the server takes the object back, so an idle session names none
        after = _named(app.read_one(engine)["sessions"], "sid", str(waits))
    session = _named(during["sessions"], "sid", str(waits))
    assert session["event"] == "enq: TX - row lock contention"
    assert session["waitedObjectName"] == seen  # ALL_OBJECTS leaves out what the account may not see
    assert session["blockingSid"] == str(held)
    assert {lock["sid"] for lock in during["lockWaits"]} >= {str(held), str(waits)}
    assert (after["waitClass"], after["waitedObjectName"]) == ("Idle", None)


def test_an_open_transaction_is_found_by_its_address(app: App) -> None:
    engine = app.engine("sharpit_reader", OWNER_SCHEMA)
    with app.database.login("sharpit_owner") as owner, app.database.login("sys") as sys:
        owner.do("UPDATE tasks SET note = 'open' WHERE id = 1")
        sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        time.sleep(2)
        row = sys.do("SELECT s.taddr, t.addr FROM v$session s, v$transaction t WHERE s.sid = :sid", sid=sid)
        taddr, addr = row[0]
        assert (type(taddr), type(addr)) == (str, bytes)
        assert taddr == addr.hex().upper()
        session = _named(app.read_one(engine)["sessions"], "sid", str(sid))
        owner.connection.rollback()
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
            assert _code(tier1, f"SELECT 1 FROM {name}") == 942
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
    for source in (area, whole):
        section = _sections(source)["statements"]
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
        with app.database.login("sharpit_owner") as other:  # the first session would run the cursor it has open
            other.do("ALTER SESSION SET optimizer_index_cost_adj = 10000")
            other.do("ALTER SESSION SET optimizer_ignore_hints = TRUE")
            other.do(statement)
        plans = "SELECT COUNT(*), COUNT(DISTINCT plan_hash_value) FROM v$sql WHERE INSTR(sql_text, :tag) > 0"
        cursors, found = sys.do(plans, tag=tag)[0], sys.do(plans.replace("v$sql", "v$sqlstats"), tag=tag)[0]
        answer("Q6 cursors and plans of one statement in V$SQL", cursors)
        assert cursors[0] > 1
        assert found[0] == 1
        tagged = sys.one("SELECT sql_id FROM v$sqlstats WHERE INSTR(sql_text, :tag) > 0", tag=tag)
        twice = "SELECT COUNT(*) FROM (SELECT sql_id FROM v$sqlstats GROUP BY sql_id, con_id HAVING COUNT(*) > 1)"
        answer("Q6 statements with several rows in V$SQLSTATS", sys.one(twice))
        exact = dict(sys.do("SELECT sql_id, TO_CHAR(force_matching_signature) FROM v$sqlstats"))
        source = app.read_one(app.engine("sharpit_reader", OWNER_SCHEMA))
    shown = {row["sqlId"]: row["forceMatchingSignature"] for row in source["statements"]}
    longest = [signature for signature in shown.values() if signature is not None and len(signature) == 20]
    answer("Q6 signatures of 20 digits in the report", f"{len(longest)} of {len(shown)}")
    assert longest
    assert {key: value for key, value in shown.items() if exact.get(key, value) != value} == {}
    assert [row["sqlId"] for row in source["statements"]].count(tagged) == 1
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
    before = [statement.split()[0].upper() for statement in _Recording.sent[:first]]
    assert before == ["SELECT", "BEGIN", "SELECT", "SELECT"]  # SQLAlchemy's own; the block opens a transaction
    assert _Recording.sent.count(readonly._SET_READ_ONLY) == 1  # and SQLAlchemy ends it: no ORA-01453, no retry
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
    found: dict[str, set[int]] = {}

    def measure(conn: Any) -> None:
        for name, sql, binds in (
            ("V$LOCK", sql_sessions.CONTENDING_LOCKS, {}),
            ("EXISTS V$SQL", sql_sessions.STATEMENTS_SCHEMA_SCOPED, {"schema": "SHARPIT_OWNER"}),
        ):
            for _ in range(5):
                started = time.perf_counter()
                rows = queries.read(conn, sql, binds, 100, ReadBudget.start(60)).values
                found.setdefault(name, set()).add(len(rows))
                took.setdefault(name, []).append(round((time.perf_counter() - started) * 1000, 1))

    owner, update = sync_app.database.login, "UPDATE tasks SET id = id WHERE id = 1"
    with owner("sharpit_owner") as holder, owner("sharpit_owner") as waiter, owner("sys") as sys:
        holder.do(update)
        blocked = threading.Thread(target=waiter.do, args=(update,))
        blocked.start()
        try:
            deadline = time.monotonic() + 20
            while not sys.one("SELECT COUNT(*) FROM v$lock WHERE request > 0"):
                assert time.monotonic() < deadline
                time.sleep(0.05)
            sync_app.run(_guarded(engine, measure))
        finally:
            holder.connection.rollback()
            blocked.join(20)
    answer("Q7 rows", found)
    answer("Q7 milliseconds", took)
    assert min(found["V$LOCK"]) >= 2  # the holder and the waiter
    assert min(found["EXISTS V$SQL"]) > 0
    assert max(sum(took.values(), [])) < STATEMENT_TIMEOUT * 1000


def _fix_date(database: Database, value: str) -> str:
    """Set FIXED_DATE in the container, or in the root when the container refuses; returns where it was set."""
    for service in ("FREEPDB1", "FREE"):
        try:
            with database.login("sys", service) as sys:
                sys.do(f"ALTER SYSTEM SET FIXED_DATE = {value}")
                return service
        except oracledb.DatabaseError as refused:
            answer(f"Q8 FIXED_DATE = {value} in {service}", refused.args[0].full_code)
    raise AssertionError("no container takes FIXED_DATE")


def test_the_age_of_a_transaction_while_the_date_is_fixed(sync_app: App) -> None:
    database, engine = sync_app.database, sync_app.engine("sharpit_reader", OWNER_SCHEMA)
    known = "SELECT name, value FROM v$parameter WHERE name IN ('fixed_date', 'sysdate_at_dbtimezone')"
    clocks = "SELECT TO_CHAR(start_date, 'YYYY-MM-DD HH24:MI:SS'), TO_CHAR(SYSDATE, 'YYYY-MM-DD HH24:MI:SS')"
    with database.login("sharpit_owner") as owner, database.login("sys") as sys:
        answer("Q8 the parameters of the image", sys.do(known))
        sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
        try:
            answer("Q8 FIXED_DATE was set in", _fix_date(database, "'2026-01-01-00:00:00'"))
            owner.do("UPDATE tasks SET note = 'fixed' WHERE id = 1")
            answer("Q8 the parameters with a fixed date", sys.do(known))
            answer("Q8 START_DATE and SYSDATE with a fixed date", sys.do(f"{clocks} FROM v$transaction"))
            fixed = sync_app.read_one(engine)
        finally:
            _fix_date(database, "NONE")
        answer("Q8 the parameters after NONE", sys.do(known))
        after = _named(sync_app.read_one(engine)["sessions"], "sid", str(sid))
        owner.connection.rollback()
    with database.login("sharpit_reader") as reader:  # so what this parameter does to the age cannot be measured here
        assert _code(reader, "ALTER SESSION SET SYSDATE_AT_DBTIMEZONE = TRUE") == 2097
    session = _named(fixed["sessions"], "sid", str(sid))
    assert (session["transactionStatus"], session["transactionAgeSeconds"]) == ("ACTIVE", None)
    assert "FIXED_DATE" in _sections(fixed)["sessions"]["reason"]
    assert after["transactionAgeSeconds"] in range(60)


def _reopen(database: Database, *changes: str) -> None:
    """Send ``changes`` to FREEPDB1 and open it again, which is when they take effect."""
    with database.login("sys") as sys:
        for change in changes:
            sys.do(change)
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
    with database.login("sys") as sys:
        zone = sys.one("SELECT DBTIMEZONE FROM dual")
        follows = sys.one("SELECT value FROM v$parameter WHERE name = 'time_at_dbtimezone'")
    answer("Q4 DBTIMEZONE and TIME_AT_DBTIMEZONE of the image", (zone, follows))
    ages: dict[str, int | None] = {}
    try:
        for value in ("OFF", "USER_SQL", "DATABASE"):
            _reopen(
                database,
                "ALTER DATABASE SET TIME_ZONE = '+05:30'",
                f"ALTER SYSTEM SET TIME_AT_DBTIMEZONE = {value} SCOPE = SPFILE",
            )
            with database.login("sharpit_owner") as owner, database.login("sys") as sys:
                owner.do("UPDATE tasks SET note = 'zone' WHERE id = 1")
                sid = owner.one("SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual")
                time.sleep(1)
                row = "SELECT start_time, TO_CHAR(start_date, 'YYYY-MM-DD HH24:MI:SS'), TO_CHAR(SYSDATE, 'HH24:MI:SS')"
                answer(f"Q4 {value}: START_TIME, START_DATE, SYSDATE", sys.do(f"{row} FROM v$transaction"))
                source = sync_app.read_one(sync_app.engine("sharpit_reader", OWNER_SCHEMA))
                session = _named(source["sessions"], "sid", str(sid))
                assert session["transactionStatus"] == "ACTIVE"
                ages[value] = session["transactionAgeSeconds"]
                owner.connection.rollback()
    finally:
        _reopen(
            database,
            f"ALTER DATABASE SET TIME_ZONE = '{zone}'",
            f"ALTER SYSTEM SET TIME_AT_DBTIMEZONE = {follows} SCOPE = SPFILE",
        )
    answer("Q4 the ages in the panel", ages)
    assert ages.pop("OFF") in range(1, 60)
    assert ages == {"USER_SQL": None, "DATABASE": None}
