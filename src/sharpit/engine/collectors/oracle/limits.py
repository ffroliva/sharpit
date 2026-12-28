"""Row limits of the ``oracle`` panel; zero is never unlimited."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

from sharpit.engine.dbread import validate_limit

if TYPE_CHECKING:
    from sharpit.settings import SharpitSettings


@dataclass(frozen=True)
class RowLimits:
    max_sessions: int = 100
    max_statements: int = 100
    max_waits: int = 50
    max_indexes: int = 500
    max_tables: int = 200
    max_tablespaces: int = 50
    max_locks: int = 100
    max_settings: int = 40

    def __post_init__(self) -> None:
        for f in fields(self):
            validate_limit(getattr(self, f.name), f.name)

    @classmethod
    def from_settings(cls, settings: SharpitSettings) -> RowLimits:
        return cls(**{f.name: getattr(settings, f"oracle_{f.name}") for f in fields(cls)})
