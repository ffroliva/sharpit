"""Which server and session answer: Oracle Database 19c or later, or no read."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.queries import Row
from sharpit.engine.dbread import ReadBudget
from sharpit.engine.masking import Masker

BEFORE_19C = ""
NOT_ORACLE = ""
_VERSION = re.compile(r"(\d)")


@dataclass(frozen=True)
class Server:
    refused: str | None = None
    version: str | None = None
    banner: str | None = None
    context: Row = field(default_factory=lambda: {})


def identify(conn: Any, budget: ReadBudget, masker: Masker) -> Server:
    """Not decided yet: every server is taken as it is."""
    try:
        queries.read(conn, queries.SESSION_CONTEXT, {}, 1, budget)
        rows = queries.read(conn, queries.VERSION_V_DOLLAR, {}, 1, budget)
    except Exception:
        return Server()
    return Server(None, None, str(rows.values), {})
