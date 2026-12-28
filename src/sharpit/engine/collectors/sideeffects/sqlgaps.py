"""Which SQL of the application is not compared with request values, by its reason in the ledger of the sensors."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from sharpit.engine import sqla
from sharpit.engine.sensors.sinks import drivers
from sharpit.engine.sources import sqlite

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext


def sources_not_recorded(ctx: SharpitContext) -> list[str]:
    """What holds at this moment. A driver outside the closed list is not seen."""
    if ctx.capture.sql_trace is None:
        return ["sql-trace"]
    suspended = ctx.capture.suspended_sources
    found: list[str] = []
    if sqla.SQLALCHEMY in sys.modules and (sqla.SQLALCHEMY in suspended or not sqla.following_statements(ctx)):
        found.append(sqla.SQLALCHEMY)
    untraced = not sqla.sqlite3_traced(ctx) or sqlite.is_replaced() or sqlite.limitations()
    if sqlite.AVAILABLE and (sqla.SQLITE3 in suspended or untraced):
        found.append(sqla.SQLITE3)
    # only a new connection can be seen, or not even that: without an engine that uses it, nothing vouches for it
    imported = {name for name in drivers.CONNECT_ONLY if name in sys.modules}
    return [*found, *sorted(imported - sqla.live_engine_drivers() if imported else ())]
