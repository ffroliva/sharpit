"""The SQLState an error carries, for the connection journal and the PostgreSQL sections."""

from __future__ import annotations

import re

_SQL_STATE = re.compile(r"[0-9A-Za-z]{2,5}")
_MAX_CAUSES = 16


def sql_state(error: BaseException) -> str | None:
    """The first well-formed SQLState of ``error``, the driver error it wraps, or a cause (BootUI ``extractSqlState``).
    ``__context__`` is not a cause: Python sets it to whatever error was being handled, related or not."""
    queue: list[BaseException] = [error]
    seen: set[int] = set()
    while queue and len(seen) < _MAX_CAUSES:
        current = queue.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        # the first is the name in psycopg, asyncpg and mysql-connector, the second in psycopg2
        for name in ("sqlstate", "pgcode"):
            value = getattr(current, name, None)
            if isinstance(value, str) and _SQL_STATE.fullmatch(value.strip()):
                return value.strip()
        queue += [e for e in (getattr(current, "orig", None), current.__cause__) if isinstance(e, BaseException)]
    return None
