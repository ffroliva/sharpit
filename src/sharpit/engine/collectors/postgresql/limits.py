"""PostgreSQL row limits, timeouts and read-one-past truncation helper."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

from sharpit.engine.dbread import (
    LOCK_TIMEOUT,
    MAX_ROW_LIMIT,
    READ_BUDGET,
    STATEMENT_TIMEOUT,
    read_one_past,
    validate_limit,
)

__all__ = ["LOCK_TIMEOUT", "MAX_ROW_LIMIT", "READ_BUDGET", "RowLimits", "STATEMENT_TIMEOUT", "read_one_past"]

if TYPE_CHECKING:
    from sharpit.settings import SharpitSettings


@dataclass(frozen=True)
class RowLimits:
    max_sessions: int = 100
    max_statements: int = 100
    max_indexes: int = 500
    max_tables: int = 200
    max_vacuum_tables: int = 200
    max_replicas: int = 10
    max_settings: int = 40

    def __post_init__(self) -> None:
        for f in fields(self):
            validate_limit(getattr(self, f.name), f.name)

    @classmethod
    def from_settings(cls, settings: SharpitSettings) -> RowLimits:
        return cls(
            max_sessions=settings.postgresql_max_sessions,
            max_statements=settings.postgresql_max_statements,
            max_indexes=settings.postgresql_max_indexes,
            max_tables=settings.postgresql_max_tables,
            max_vacuum_tables=settings.postgresql_max_vacuum_tables,
            max_replicas=settings.postgresql_max_replicas,
            max_settings=settings.postgresql_max_settings,
        )

    def to_dto(self) -> dict[str, int]:
        return {
            "maxSessions": self.max_sessions,
            "maxStatements": self.max_statements,
            "maxIndexes": self.max_indexes,
            "maxTables": self.max_tables,
            "maxVacuumTables": self.max_vacuum_tables,
            "maxReplicas": self.max_replicas,
            "maxSettings": self.max_settings,
        }
