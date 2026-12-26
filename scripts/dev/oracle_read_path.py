"""What a read-only read through SQLAlchemy can rely on when the server is Oracle, measured on a throwaway container.

    uv run --with oracledb python scripts/dev/oracle_read_path.py [--image gvenzl/oracle-free:23-slim-faststart]

Needs Docker: it starts the image with a random password, probes it with the ``oracle+oracledb`` and the
``oracle+oracledb_async`` dialect and removes the container. Nothing of sharpit is imported. Each line is
``question | driver | command -> result``; a refusal stands beside the same command succeeding without the read-only
transaction, because a refusal alone proves nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import secrets
import subprocess
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import oracledb
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

READ_ONLY = "SET TRANSACTION READ ONLY"
INSERT = "INSERT INTO probe_owner.t (id) VALUES (1)"
COUNT = "SELECT COUNT(*) FROM probe_owner.t"
ONE = "SELECT 1 FROM dual"
SLOW = "SELECT COUNT(*) FROM all_objects a, all_objects b, all_objects c WHERE a.object_id + b.object_id > c.object_id"
SESSION = "SELECT SYS_CONTEXT('USERENV', 'SESSION_USER'), SYS_CONTEXT('USERENV', 'ISDBA') FROM dual"
SID = "SELECT TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) FROM dual"
MARKER = "/* bootui:oracle */ "  # BootUI's OracleSql.MARKER: the colon in it is the question
VIEWS = ("V_$SESSION", "V_$TRANSACTION", "V_$SQLSTATS", "V_$STATNAME", "V_$SESSTAT")
READY_SECONDS = 300.0
ORPHAN_SECONDS = 20  # how long a cancelled query is watched on the server

SyncRead = Callable[[sa.Connection], Any]


def code(error: DBAPIError) -> str:
    found = re.search(r"(?:ORA|DPY)-\d+", str(error.orig))
    return found.group() if found else type(error.orig).__name__


def attempt(conn: sa.Connection, sql: str, params: Mapping[str, Any] | None = None) -> str:
    """``ok`` or the server's (``ORA-``) or driver's (``DPY-``) error code."""
    try:
        conn.exec_driver_sql(sql, dict(params) if params else None)
    except DBAPIError as error:
        return code(error) + (" (SQLAlchemy invalidated the connection)" if error.connection_invalidated else "")
    return "ok"


def scalar(conn: sa.Connection, sql: str, params: Mapping[str, Any] | None = None) -> Any:
    return conn.exec_driver_sql(sql, dict(params) if params else None).scalar()


def driver_connection(conn: sa.Connection) -> Any:
    """python-oracledb's own connection, below SQLAlchemy's asyncio adapter."""
    return conn.connection.driver_connection


@dataclass
class Server:
    port: int
    password: str
    is_async: bool = False
    runner: asyncio.Runner = field(default_factory=asyncio.Runner)

    @property
    def driver(self) -> str:
        return "async" if self.is_async else "sync"

    def engine(self, user: str, mode: str = "SYSDBA", **options: Any) -> sa.Engine | AsyncEngine:
        url = sa.URL.create(
            "oracle+oracledb_async" if self.is_async else "oracle+oracledb",
            user,
            self.password,
            "127.0.0.1",
            self.port,
            query={"service_name": "FREEPDB1"},
        )
        if user == "sys":
            options["connect_args"] = {"mode": getattr(oracledb, f"AUTH_MODE_{mode}")}
        options = {"pool_size": 1, "max_overflow": 0, **options}
        return create_async_engine(url, **options) if self.is_async else sa.create_engine(url, **options)

    def run(self, engine: sa.Engine | AsyncEngine, read: SyncRead) -> Any:
        """One checkout: ``read(connection)``, then the connection goes back to the pool."""
        if isinstance(engine, sa.Engine):
            with engine.connect() as conn:
                return read(conn)

        async def go() -> Any:
            async with engine.connect() as conn:
                return await conn.run_sync(read)

        return self.runner.run(go())

    def once(self, user: str, read: SyncRead, mode: str = "SYSDBA", **options: Any) -> Any:
        engine = self.engine(user, mode, **options)
        try:
            return self.run(engine, read)
        finally:
            self.dispose(engine)

    def dispose(self, engine: sa.Engine | AsyncEngine) -> None:
        if isinstance(engine, sa.Engine):
            engine.dispose()
        else:
            self.runner.run(engine.dispose())

    def say(self, question: str, command: str, result: object) -> None:
        print(f"{question} | {self.driver} | {command} -> {result}", flush=True)


def prepare(server: Server) -> None:
    def create(conn: sa.Connection) -> None:
        for user in ("probe_owner", "probe_reader"):
            conn.exec_driver_sql(f'CREATE USER {user} IDENTIFIED BY "{server.password}" QUOTA 10M ON users')
            conn.exec_driver_sql(f"GRANT CREATE SESSION, CREATE TABLE TO {user}")
        conn.exec_driver_sql("CREATE TABLE probe_owner.t (id NUMBER(19))")
        conn.exec_driver_sql("GRANT SELECT, INSERT, UPDATE, DELETE ON probe_owner.t TO probe_reader")
        conn.exec_driver_sql("GRANT SELECT, INSERT ON probe_owner.t TO sysbackup, sysdg")
        for view in VIEWS:
            conn.exec_driver_sql(f"GRANT READ ON SYS.{view} TO probe_reader")

    server.once("sys", create)


def s1_first_statement(server: Server) -> None:
    engine = server.engine("probe_owner", pool_pre_ping=True)
    for state in ("new connection", "reused connection, pre-ping"):
        server.say("S1", f"{READ_ONLY} [{state}]", server.run(engine, lambda c: attempt(c, READ_ONLY)))

    def after(first: str) -> SyncRead:
        return lambda c: f"{attempt(c, first)}, then {attempt(c, READ_ONLY)}"

    server.say("S1", f"{COUNT}; {READ_ONLY}", server.run(engine, after(COUNT)))
    server.say("S1", f"control: {INSERT}; {READ_ONLY}", server.run(engine, after(INSERT)))
    server.dispose(engine)

    def autocommit(conn: sa.Connection) -> str:
        seen = getattr(conn.connection.dbapi_connection, "autocommit", "missing")
        return f"autocommit={seen!r}, {attempt(conn, READ_ONLY)}, INSERT {attempt(conn, INSERT)}"

    server.say("S1", f"{READ_ONLY}; {INSERT} [default isolation]", server.once("probe_owner", autocommit))
    command = f"{READ_ONLY}; {INSERT} [isolation_level=AUTOCOMMIT]"
    server.say("S1", command, server.once("probe_owner", autocommit, isolation_level="AUTOCOMMIT"))
    clear(server)


def clear(server: Server) -> None:
    def delete(conn: sa.Connection) -> None:
        conn.exec_driver_sql("DELETE FROM probe_owner.t")
        conn.commit()

    server.once("probe_owner", delete)


STATE = (
    "SELECT NVL2(s.taddr, 'transaction', 'no transaction') || ', V$TRANSACTION rows ' ||"
    " (SELECT COUNT(*) FROM v$transaction t WHERE t.addr = s.taddr) || ', LOCAL_TRANSACTION_ID ' ||"
    " NVL(DBMS_TRANSACTION.LOCAL_TRANSACTION_ID, 'null')"
    " FROM v$session s WHERE s.sid = SYS_CONTEXT('USERENV', 'SID')"
)


def s2_read_back(server: Server) -> None:
    engine = server.engine("probe_reader")
    states = {"nothing": ONE, READ_ONLY: READ_ONLY, "SET TRANSACTION READ WRITE": "SET TRANSACTION READ WRITE"}
    for name, first in {**states, "control: an INSERT": INSERT}.items():

        def state(conn: sa.Connection, first: str = first) -> str:
            conn.exec_driver_sql(first)
            return str(scalar(conn, STATE))

        server.say("S2", f"state after {name}", server.run(engine, state))

    # what a session can do to find out, each beside the same statement in a normal transaction
    lock, create = "SELECT id FROM probe_owner.t FOR UPDATE", "CREATE TABLE probe_reader.d (id NUMBER)"
    for probe in (INSERT, lock, READ_ONLY, create):
        for first in ("SET TRANSACTION READ WRITE", READ_ONLY):

            def both(conn: sa.Connection, first: str = first, probe: str = probe) -> str:
                conn.exec_driver_sql(first)
                outcome = attempt(conn, probe)
                conn.rollback()
                attempt(conn, "DROP TABLE probe_reader.d PURGE")
                return outcome

            server.say("S2", f"{first}; {probe}", server.run(engine, both))

    def after_ddl(conn: sa.Connection) -> str:
        outcome = ", then ".join(attempt(conn, sql) for sql in (READ_ONLY, create, INSERT))
        conn.rollback()
        attempt(conn, "DROP TABLE probe_reader.d PURGE")
        return outcome

    server.say("S2", f"{READ_ONLY}; {create}; {INSERT}", server.run(engine, after_ddl))
    server.dispose(engine)


def s3_privileged_logins(server: Server) -> None:
    logins = (("probe_owner", ""), ("system", ""), ("sys", "SYSDBA"), ("sys", "SYSBKP"), ("sys", "SYSDGD"))
    for user, mode in logins:
        engine, login = server.engine(user, mode), f"{user} {mode}".strip()
        try:
            who = server.run(engine, lambda c: tuple(c.exec_driver_sql(SESSION).one()))
        except DBAPIError as error:
            server.say("S3", f"SESSION_USER, ISDBA [login {login}]", code(error))
            server.dispose(engine)
            continue
        server.say("S3", f"SESSION_USER, ISDBA [login {login}]", who)
        for first in (None, READ_ONLY):

            def write(conn: sa.Connection, first: str | None = first) -> str:
                before = scalar(conn, COUNT)
                conn.rollback()
                if first:
                    conn.exec_driver_sql(first)
                outcome = attempt(conn, INSERT)
                conn.commit()
                return f"{outcome}, rows committed {scalar(conn, COUNT) - before}"

            command = f"{first}; {INSERT}" if first else f"control: {INSERT}"
            server.say("S3", f"{command}; COMMIT [login {login}]", server.run(engine, write))
        server.dispose(engine)
    clear(server)


def s4_binds(server: Server) -> None:
    owner_cap = {"owner": "SYS", "cap": 3}
    statements = {
        "marker, :owner, :cap": (
            f"{MARKER}SELECT object_name FROM all_objects WHERE owner = :owner FETCH FIRST :cap ROWS ONLY",
            owner_cap,
        ),
        "'HH24:MI:SS' beside binds": (
            f"{MARKER}SELECT TO_CHAR(created, 'YYYY-MM-DD\"T\"HH24:MI:SS') FROM all_objects"
            " WHERE owner = :owner FETCH FIRST :cap ROWS ONLY",
            owner_cap,
        ),
        "NOT LIKE '/* bootui:%' beside binds": (
            f"{MARKER}SELECT object_name FROM all_objects WHERE owner = :owner"
            " AND object_name NOT LIKE '/* bootui:%' FETCH FIRST :cap ROWS ONLY",
            owner_cap,
        ),
        "marker and 'HH24:MI:SS', no bind": (f"{MARKER}SELECT TO_CHAR(SYSDATE, 'HH24:MI:SS') FROM dual", None),
    }
    for name, (sql, params) in statements.items():

        def rows(conn: sa.Connection, sql: str = sql, params: Mapping[str, Any] | None = params) -> str:
            try:
                found = conn.exec_driver_sql(sql, dict(params) if params else None).all()
            except DBAPIError as error:
                return str(error.orig)
            return f"{len(found)} rows, first {found[0][0]!r}"

        server.say("S4", f"exec_driver_sql [{name}]", server.once("probe_owner", rows))


def s5_signature(server: Server) -> None:
    columns = "force_matching_signature, TO_CHAR(force_matching_signature) FROM v$sqlstats"
    sql = f"SELECT {columns} WHERE force_matching_signature > 1e19"

    def judge(rows: list[Any]) -> str:
        wrong = sum(1 for number, text in rows if str(number) != text)
        kinds = sorted({type(number).__name__ for number, _ in rows})
        return f"{len(rows)} signatures of 20 digits, type {kinds}, {wrong} differ from TO_CHAR, e.g. {rows[0]}"

    def through_sqlalchemy(conn: sa.Connection) -> str:
        return judge([tuple(row) for row in conn.exec_driver_sql(sql)])

    def through_driver(conn: sa.Connection) -> str:
        cursor = conn.connection.cursor()  # the DBAPI cursor: no SQLAlchemy result handling
        cursor.execute(sql)
        return judge(list(cursor.fetchall()))

    server.say("S5", f"exec_driver_sql {sql}", server.once("probe_reader", through_sqlalchemy))
    server.say("S5", "the same through a DBAPI cursor", server.once("probe_reader", through_driver))


def s6_timeout(server: Server) -> None:
    engine = server.engine("probe_owner")

    limits = (1000,) if server.is_async else (15000, 1000)  # the long one is the control: the query does run that long
    for limit in limits:

        def timed_out(conn: sa.Connection, limit: int = limit) -> str:
            conn.exec_driver_sql(READ_ONLY)
            driver_connection(conn).call_timeout = limit
            started = time.monotonic()
            slow = attempt(conn, SLOW)
            took = time.monotonic() - started
            driver_connection(conn).call_timeout = 0
            after = "not usable" if conn.invalidated else f"{attempt(conn, ONE)}, INSERT {attempt(conn, INSERT)}"
            return f"{slow} after {took:.1f} s, then {ONE}: {after}"

        server.say("S6", f"call_timeout = {limit}; slow query", server.run(engine, timed_out))
    server.say("S6", f"next checkout: {INSERT}", server.run(engine, lambda c: attempt(c, INSERT)))
    if isinstance(engine, AsyncEngine):
        for limit in (0, 0, 0, 4000):
            result = server.runner.run(_cancelled(server, engine, limit))
            server.say("S6", f"call_timeout = {limit}; task.cancel() 2 s into the slow query", result)
        server.say("S6", f"next checkout: {INSERT}", server.run(engine, lambda c: attempt(c, INSERT)))
    server.dispose(engine)


async def _cancelled(server: Server, engine: AsyncEngine, limit: int) -> str:
    monitor = server.engine("probe_reader")
    assert isinstance(monitor, AsyncEngine)
    # a session number is used again at once, so the serial number belongs to the identity
    find = "SELECT sid, serial# FROM v$session WHERE sid = :sid"
    watch = (
        "SELECT NVL(MAX(CASE WHEN sid = :sid AND serial# = :serial THEN status END), 'gone')"
        " || ', sessions on this SQL '"
        " || COUNT(CASE WHEN sql_text LIKE 'SELECT COUNT(*) FROM all_objects a, all_objects b%' THEN 1 END)"
        " FROM v$session LEFT JOIN v$sqlstats USING (sql_id)"
    )

    async def ask(sql: str, params: dict[str, int]) -> Any:
        async with monitor.connect() as conn:
            return (await conn.exec_driver_sql(sql, params)).one()

    async def server_states(session: dict[str, int]) -> str:
        """Each state of the session on the server, with the seconds since the cancel, until it no longer works."""
        started, seen, last = time.monotonic(), list[str](), ""
        while (elapsed := time.monotonic() - started) < ORPHAN_SECONDS:
            now = str((await ask(watch, session))[0])
            if now != last:
                seen.append(f"{now} at {elapsed:.1f} s")
                last = now
            if now.endswith(" 0"):
                return ", ".join(seen)
            await asyncio.sleep(0.5)
        return ", ".join([*seen, f"unchanged at {ORPHAN_SECONDS} s"])

    async with engine.connect() as conn:
        sid = int((await conn.exec_driver_sql(SID)).scalar_one())
        session = dict(zip(("sid", "serial"), await ask(find, {"sid": sid}), strict=True))
        await conn.rollback()
        await conn.exec_driver_sql(READ_ONLY)
        (await conn.get_raw_connection()).driver_connection.call_timeout = limit  # pyright: ignore[reportOptionalMemberAccess]
        task = asyncio.create_task(conn.exec_driver_sql(SLOW))
        await asyncio.sleep(2)
        before = (await ask(watch, session))[0]
        task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        states = await server_states(session)
        try:
            async with asyncio.timeout(20):
                then = await conn.run_sync(lambda c: f"{attempt(c, ONE)}, INSERT {attempt(c, INSERT)}")
        except Exception as error:  # noqa: BLE001 - whatever the driver raises here is the answer
            then = type(error).__name__
    await monitor.dispose()
    return f"{type(outcome).__name__}; server session {before}, after the cancel {states}; then {ONE}: {then}"


def s7_denied_view(server: Server) -> None:
    denied = "SELECT COUNT(*) FROM sys.v_$sga"  # probe_owner holds no grant on it

    def plain(conn: sa.Connection) -> str:
        conn.exec_driver_sql(READ_ONLY)
        return ", then ".join(attempt(conn, sql) for sql in (denied, COUNT, INSERT))

    def nested(conn: sa.Connection) -> str:
        conn.exec_driver_sql(READ_ONLY)
        try:
            with conn.begin_nested():
                conn.exec_driver_sql(denied)
        except DBAPIError:
            return ", then ".join(attempt(conn, sql) for sql in (COUNT, INSERT))
        return "the denied view was readable"

    server.say("S7", f"{READ_ONLY}; {denied}; {COUNT}; {INSERT}", server.once("probe_owner", plain))

    def fresh(conn: sa.Connection) -> str:
        """How long a table that was just created cannot be read inside a read-only transaction."""
        conn.exec_driver_sql("CREATE TABLE probe_owner.fresh (id NUMBER)")
        started, first = time.monotonic(), ""
        while True:
            conn.exec_driver_sql(READ_ONLY)
            outcome = attempt(conn, "SELECT COUNT(*) FROM probe_owner.fresh")
            conn.rollback()
            first = first or outcome
            if outcome == "ok" or time.monotonic() - started > ORPHAN_SECONDS:
                break
            time.sleep(0.5)
        conn.exec_driver_sql("DROP TABLE probe_owner.fresh PURGE")
        return f"{first}, then {outcome} after {time.monotonic() - started:.1f} s"

    server.say("S7", f"CREATE TABLE fresh; {READ_ONLY}; SELECT from fresh", server.once("probe_owner", fresh))
    server.say("S7", f"{READ_ONLY}; begin_nested() around the denied view", server.once("probe_owner", nested))


def s8_statement_cache(server: Server) -> None:
    parses = (
        "SELECT s.value FROM v$sesstat s JOIN v$statname n ON n.statistic# = s.statistic#"
        " WHERE s.sid = :sid AND n.name = 'parse count (total)'"
    )
    engine, monitor = server.engine("probe_owner"), server.engine("probe_reader")
    sid = int(server.run(engine, lambda c: scalar(c, SID)))

    def execute(label: str, count: int) -> SyncRead:
        return lambda c: [c.exec_driver_sql(f"SELECT {n} AS {label} FROM dual").all() for n in range(count)]

    def cost(label: str, count: int) -> int:
        def now() -> int:
            return int(server.run(monitor, lambda c: scalar(c, parses, {"sid": sid})))

        before = now()
        server.run(engine, execute(label, count))
        return now() - before

    cost("app", 5)
    for between in (0, 10, 40):
        cost("app", 5)  # warm again
        cost(f"panel{between}", between)
        server.say("S8", f"5 cached statements, {between} others, the same 5: parses", cost("app", 5))
    size = server.run(engine, lambda c: driver_connection(c).stmtcachesize)
    server.say("S8", "connection.stmtcachesize", size)
    server.dispose(engine)
    server.dispose(monitor)


def s9_given_back(server: Server) -> None:
    engine = server.engine("probe_owner")

    def read(conn: sa.Connection) -> str:
        conn.exec_driver_sql(READ_ONLY)
        driver_connection(conn).call_timeout = 5000
        return f"{attempt(conn, COUNT)}, INSERT {attempt(conn, INSERT)}"

    def write(conn: sa.Connection) -> str:
        outcome = f"INSERT {attempt(conn, INSERT)}, call_timeout {driver_connection(conn).call_timeout}"
        conn.commit()
        return outcome

    first = server.run(engine, lambda c: (id(driver_connection(c)), read(c)))
    second = server.run(engine, lambda c: (id(driver_connection(c)), write(c)))
    server.say("S9", f"{READ_ONLY}; call_timeout = 5000; {COUNT}; {INSERT}", first[1])
    server.say("S9", f"next checkout, same connection {first[0] == second[0]}", second[1])
    server.dispose(engine)
    clear(server)


def s11_two_statements(server: Server) -> None:
    """Whether the driver takes a second statement behind a SELECT in one call."""

    table = f"probe_owner.two_{server.driver}"

    def both(conn: sa.Connection) -> str:
        conn.exec_driver_sql(READ_ONLY)
        return attempt(conn, f"{ONE}; DROP TABLE {table}")

    def count(conn: sa.Connection) -> str:
        return attempt(conn, f"SELECT COUNT(*) FROM {table}")

    server.once("probe_owner", lambda c: c.exec_driver_sql(f"CREATE TABLE {table} (id NUMBER(19))"))
    server.say("S11", f"the table before: {count.__name__}", server.once("probe_owner", count))
    server.say("S11", f"{READ_ONLY}; '{ONE}; DROP TABLE {table}' in one call", server.once("probe_owner", both))
    server.say("S11", f"the table afterwards: {count.__name__}", server.once("probe_owner", count))


@contextmanager
def driver_pool(server: Server) -> Generator[sa.Engine | AsyncEngine]:
    """An engine without a pool of its own over one session of python-oracledb's pool."""
    options: dict[str, Any] = {
        "user": "probe_owner",
        "password": server.password,
        "dsn": f"127.0.0.1:{server.port}/FREEPDB1",
        "min": 1,
        "max": 1,
    }
    if server.is_async:

        async def create() -> Any:
            return oracledb.create_pool_async(**options)

        pool = server.runner.run(create())
        engine: sa.Engine | AsyncEngine = create_async_engine(
            "oracle+oracledb_async://", async_creator=pool.acquire, poolclass=sa.NullPool
        )
    else:
        pool = oracledb.create_pool(**options)
        engine = sa.create_engine("oracle+oracledb://", creator=pool.acquire, poolclass=sa.NullPool)
    try:
        yield engine
    finally:
        server.dispose(engine)
        if server.is_async:
            server.runner.run(pool.close(force=True))
        else:
            pool.close(force=True)


def session_state(conn: sa.Connection) -> str:
    """The session (its SID), the limit that stayed on it, and whether it still refuses a write."""
    outcome = f"SID {scalar(conn, SID)}, call_timeout {driver_connection(conn).call_timeout}"
    outcome += f", INSERT {attempt(conn, INSERT)}"
    conn.rollback()
    return outcome


def s12_driver_pool(server: Server) -> None:
    """What the next user of a driver's pool gets after a release, an invalidate(), a drop and a failed rollback."""

    def begin(conn: sa.Connection) -> Any:
        conn.exec_driver_sql(READ_ONLY)
        driver = driver_connection(conn)
        driver.call_timeout = 5000
        return driver

    def release(conn: sa.Connection) -> None:
        begin(conn)

    def invalidate(conn: sa.Connection) -> None:
        begin(conn)
        conn.invalidate()

    def drop(conn: sa.Connection) -> None:
        driver = begin(conn)
        dropped = driver._pool.drop(driver)
        if server.is_async:
            sa.util.await_only(dropped)
        conn.invalidate()

    def failed_rollback(conn: sa.Connection) -> None:
        begin(conn).call_timeout = 1  # a round trip that cannot finish in time
        server.say("S12", "ROLLBACK with call_timeout = 1", rollback(conn))
        server.say("S12", "the same connection after it", attempt(conn, ONE))

    for end in (release, invalidate, drop, failed_rollback):
        with driver_pool(server) as engine:
            before = server.run(engine, session_state)
            server.run(engine, end)
            server.say("S12", f"{end.__name__}: the pool's session before", before)
            server.say("S12", f"{end.__name__}: the pool's session after", server.run(engine, session_state))


def rollback(conn: sa.Connection) -> str:
    try:
        conn.rollback()
    except DBAPIError as error:
        return code(error)
    return "ok"


def s13_cancelled(server: Server) -> None:
    """What the next user of a driver's pool gets after a cancelled read (asyncio only)."""
    if not server.is_async:
        return
    with driver_pool(server) as engine:
        assert isinstance(engine, AsyncEngine)

        def read(conn: sa.Connection) -> None:
            conn.exec_driver_sql(READ_ONLY)
            driver_connection(conn).call_timeout = 60_000
            conn.exec_driver_sql(SLOW)

        async def cancelled() -> str:
            async with engine.connect() as conn:
                async with asyncio.timeout(2):
                    await conn.run_sync(read)
            return "finished"

        before = server.run(engine, session_state)
        try:
            outcome = server.runner.run(cancelled())
        except TimeoutError:
            outcome = "cancelled"
        server.say("S13", "the pool's session before", before)
        server.say(
            "S13", f"a slow SELECT, {outcome} after 2 s; the pool's session after", server.run(engine, session_state)
        )


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


@contextmanager
def container(image: str) -> Generator[Server]:
    """The image on a free loopback port, once it accepts a login; S10 is what that took."""
    docker("pull", "--quiet", image)
    password = "P" + secrets.token_hex(12)
    started = time.monotonic()
    name = docker(
        "run", "--detach", "--rm", "--publish", "127.0.0.1::1521", "--env", f"ORACLE_PASSWORD={password}", image
    )
    try:
        server = Server(int(docker("port", name, "1521/tcp").rsplit(":", 1)[1]), password)
        while True:
            try:
                server.once("system", lambda c: scalar(c, ONE))
                break
            except DBAPIError:
                if time.monotonic() - started > READY_SECONDS:
                    raise
                time.sleep(0.5)
        ready = time.monotonic() - started
        digest, size = docker("image", "inspect", "--format", "{{index .RepoDigests 0}} {{.Size}}", image).split()
        server.say("S10", f"docker image inspect {digest}", f"{int(size) / 1e9:.2f} GB")
        server.say("S10", "docker run until the first login", f"{ready:.1f} s")
        yield server
    finally:
        docker("rm", "--force", "--volumes", name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default="gvenzl/oracle-free:23-slim-faststart")
    options = parser.parse_args()
    questions = (
        s3_privileged_logins,
        s1_first_statement,
        s2_read_back,
        s9_given_back,
        s4_binds,
        s5_signature,
        s6_timeout,
        s7_denied_view,
        s8_statement_cache,
        s12_driver_pool,
        s13_cancelled,
        s11_two_statements,
    )
    print(f"SQLAlchemy {sa.__version__}, oracledb {oracledb.__version__}")
    with container(options.image) as sync:
        prepare(sync)
        for server in (sync, Server(sync.port, sync.password, is_async=True)):
            for question in questions:
                try:
                    question(server)
                except Exception as error:  # noqa: BLE001 - one question that breaks must not hide the others
                    server.say(question.__name__, "stopped", f"{type(error).__name__}: {error}")
            server.runner.close()


if __name__ == "__main__":
    main()
