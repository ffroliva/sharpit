"""MySQL row limits, timeouts and read-one-past truncation helper."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

from sharpit.engine.dbread import (
    LOCK_TIMEOUT,
    MAX_ROW_LIMIT,
    READ_BUDGET,
    STATEMENT_TIMEOUT,
    ReadBudget,
    read_one_past,
    validate_limit,
)

__all__ = [
    "LOCK_TIMEOUT",
    "MAX_ROW_LIMIT",
    "READ_BUDGET",
    "ReadBudget",
    "RowLimits",
    "STATEMENT_TIMEOUT",
    "read_one_past",
]

if TYPE_CHECKING:
    from sharpit.settings import SharpitSettings


@dataclass(frozen=True)
class RowLimits:
    max_sessions: int = 100
    max_statements: int = 100
    max_indexes: int = 500
    max_tables: int = 200
    max_lock_waits: int = 100
    max_replication_channels: int = 10
    max_settings: int = 40

    def __post_init__(self) -> None:
        for f in fields(self):
            validate_limit(getattr(self, f.name), f.name)

    @classmethod
    def from_settings(cls, settings: SharpitSettings) -> RowLimits:
        return cls(
            max_sessions=settings.mysql_max_sessions,
            max_statements=settings.mysql_max_statements,
            max_indexes=settings.mysql_max_indexes,
            max_tables=settings.mysql_max_tables,
            max_lock_waits=settings.mysql_max_lock_waits,
            max_replication_channels=settings.mysql_max_replication_channels,
            max_settings=settings.mysql_max_settings,
        )
