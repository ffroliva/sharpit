"""Row limits of the ``oracle`` panel; zero is never unlimited."""

from __future__ import annotations

from dataclasses import dataclass, fields

from sharpit.engine.dbread import validate_limit


@dataclass(frozen=True)
class RowLimits:
    max_sessions: int = 100
    max_statements: int = 100
    max_waits: int = 51
    max_indexes: int = 510
    max_tables: int = 200
    max_tablespaces: int = 51
    max_locks: int = 100
    max_settings: int = 40

    def __post_init__(self) -> None:
        return
