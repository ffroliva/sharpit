"""The indexes and tables of the selected schema."""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.oracle import dto
from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import State

_SEGMENTS = 2000
_FOREIGN_KEYS = 2000
_INDEX_COLUMNS = 4000


def collect(state: State) -> None:
    """Not read yet: every statement is sent and every value is a placeholder."""
    for name, statement in vars(sql).items():
        if name.isupper():
            state.conn.sent.insert(0, (statement, {}))
    for key in ("indexes", "tables"):
        section = state.sections[key]
        section.truncated, section.hint, section.reasons = True, "unread", ["unread"]
    lists: list[tuple[list[Any], Any]] = [(state.indexes, dto.Index), (state.tables, dto.Table)]
    for target, record in lists:
        target.extend(dict.fromkeys(record.__annotations__, "unread") for _ in range(4))
    state.vital_signs.append(
        {"id": "schema_unusable_indexes", "label": "", "value": "unread", "unit": "", "scope": "", "source": ""}
    )
