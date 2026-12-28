"""Which database drivers a request used beside SQLAlchemy, whose statements no SQL source records.

A statement is compared with the request's values only where SQL capture records it: through SQLAlchemy or the
``sqlite3`` module. Each group watches the function every statement of one driver passes through, and counts the calls
SQLAlchemy did not make. It reads no argument, so neither a statement nor a value is seen here.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from sharpit.engine.sensors.sinks.checks import CheckGroup, GroupSpec
from sharpit.engine.sensors.sinks.watch import Watch, WatchHub, hub, module_name

if TYPE_CHECKING:
    from types import FrameType

    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.sensors.rows import HandOver

_FRAMES = 32
# a connection SQLAlchemy opens runs the application's ``connect`` listeners below one of these, as sources/sqlite.py
_SQLALCHEMY_INNER = ("sqlalchemy.pool", "sqlalchemy.engine", "sqlalchemy.event")
# written in C, or without a Python function for each statement: a connection opened before the watch is not seen
CONNECT_ONLY = ("psycopg2", "pyodbc")


def _nothing() -> None:
    return None


def _driver(name: str, module: str, *functions: str) -> GroupSpec:
    in_requests = name not in CONNECT_ONLY  # a connection is opened outside a request and used in one
    watches = tuple(Watch(module, function, _nothing, requests_only=in_requests) for function in functions)
    return GroupSpec(name, f"{name} beside SQLAlchemy", name, watches)


_STATEMENTS = ("execute", "executemany")
DRIVERS: tuple[GroupSpec, ...] = (
    _driver("aiosqlite", "aiosqlite.core", "Connection._execute"),
    _driver(
        "asyncpg",
        "asyncpg.connection",
        *(f"Connection.{function}" for function in ("execute", "_get_statement", "_copy_out", "_copy_in")),
    ),
    _driver(
        "psycopg",
        "psycopg",
        *(f"{kind}.{function}" for kind in ("Cursor", "AsyncCursor") for function in (*_STATEMENTS, "stream")),
        *(f"{kind}.execute" for kind in ("ServerCursor", "AsyncServerCursor")),
        "Cursor._start_copy_gen",
    ),
    _driver("psycopg2", "psycopg2", "connect"),
    _driver("pymysql", "pymysql.connections", "Connection.query"),
    _driver("MySQLdb", "MySQLdb.connections", "Connection.query"),
    _driver(
        "oracledb",
        "oracledb",
        *(f"{kind}.{function}" for kind in ("Cursor", "AsyncCursor") for function in (*_STATEMENTS, "callproc")),
    ),
    # a connection taken out of SQLAlchemy: its listeners see no statement of it
    GroupSpec(
        "sqlalchemy-raw-connection",
        "connections taken out of SQLAlchemy",
        "sqlalchemy-raw-connection",
        (
            Watch("sqlalchemy.engine", "Engine.raw_connection", _nothing, own_calls=False, requests_only=True),
            Watch(
                "sqlalchemy.ext.asyncio", "AsyncEngine.raw_connection", _nothing, own_calls=False, requests_only=True
            ),
        ),
    ),
)
NAMES = (*(spec.id for spec in DRIVERS), "pyodbc")


def _beside_sqlalchemy(package: str, caller: FrameType | None) -> bool:
    """Whether the application made the call: the first caller outside the driver and asyncio is not SQLAlchemy, and no
    pool or event of SQLAlchemy is above it. Reads module names only."""
    outside = False
    for _ in range(_FRAMES):
        if caller is None:
            break
        name = module_name(caller) or ""
        if not outside and name.partition(".")[0] not in (package, "asyncio"):
            if name.startswith("sqlalchemy."):
                return False
            outside = True
        if name.startswith(_SQLALCHEMY_INNER):
            return False
        caller = caller.f_back
    return True


class DriverGroup(CheckGroup):
    """One driver's watched functions: a call SQLAlchemy did not make is counted, never recorded."""

    def __init__(self, spec: GroupSpec, context_id: str, rows: HandOver, watch_hub: WatchHub = hub) -> None:
        super().__init__(spec, context_id, rows, watch_hub.recheck)
        self.name = spec.id
        self._used = False

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None:
        del values, request
        if not self._used and _beside_sqlalchemy(watch.module.partition(".")[0], caller):
            self._used = True

    @property
    def unrecorded(self) -> bool:
        """Whether the application used the driver itself, or whether it did cannot be told."""
        status = self.status
        loaded = any(watch.module in sys.modules for watch in self.watches)
        return self._used or (loaded and bool(status.reason or status.errors or status.replaced))
