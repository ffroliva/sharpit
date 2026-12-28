"""Which SQL of the application is not compared with request values, by the name of what does not record it."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sharpit.engine import sqla
from sharpit.engine.sensors.sinks import drivers
from sharpit.engine.sources import sqlite

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

SQL_TRACE = "sql-trace"
NAMES = frozenset({SQL_TRACE, sqla.SQLALCHEMY, sqla.SQLITE3, *drivers.NAMES})


def sql_not_recorded(ctx: SharpitContext, used: Iterable[str]) -> list[str]:
    """Names of ``NAMES``; ``used`` are the drivers an application called beside SQLAlchemy. A driver outside the closed
    list is not seen, and neither is one that was imported by the request that first uses it."""
    if ctx.capture.sql_trace is None:
        return [SQL_TRACE]
    suspended = ctx.capture.suspended_sources
    found = set(used)
    if sqla.SQLALCHEMY in sys.modules and (sqla.SQLALCHEMY in suspended or not sqla.following_statements(ctx)):
        found.add(sqla.SQLALCHEMY)
    if sqlite.AVAILABLE and (sqla.SQLITE3 in suspended or not sqla.sqlite3_traced(ctx) or sqlite.limitations()):
        found.add(sqla.SQLITE3)
    if imported := [name for name in drivers.CONNECT_ONLY if name in sys.modules]:
        # only a new connection can be seen, or not even that: without an engine that uses it, nothing vouches for it
        found.update(set(imported) - sqla.live_engine_drivers())
    return sorted(found)
