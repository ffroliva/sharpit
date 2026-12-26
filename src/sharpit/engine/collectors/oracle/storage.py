"""The tablespaces and undo intervals of the ``oracle`` panel."""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.oracle import dto
from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import State


def collect(state: State) -> None:
    """Not read yet: every statement is sent and every value is a placeholder."""
    for name, statement in vars(sql).items():
        if name.isupper():
            state.conn.sent.insert(0, (statement, {}))
    for key in ("storage",):
        section = state.sections[key]
        section.truncated, section.hint, section.reasons = True, "unread", ["unread"]
    lists: list[tuple[list[Any], Any]] = [(state.tablespaces, dto.Tablespace), (state.undo_intervals, dto.UndoInterval)]
    for target, record in lists:
        target.extend(dict.fromkeys(record.__annotations__, "unread") for _ in range(4))
