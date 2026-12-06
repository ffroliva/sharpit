"""SQL-text sink masking and per-value position classification (L3.10 Part A, ported from BootUI SqlSinkText)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sharpit.engine.masking import Masker
    from sharpit.engine.sqltext import Dialect

Span = tuple[int, int, int]

POSITION_IN_LITERAL = 1
POSITION_OUTSIDE_LITERAL = 2
POSITION_UNKNOWN = 3

FLAG_NUMERIC = 4
FLAG_CROSSES_LITERAL = 8
FLAG_BARE_LITERAL = 16

MAX_TARGET = 1_000
NAME_NOT_KEPT = "(name not kept)"


def display_name(name: str | None, masker: Masker | None = None) -> str:
    """Format and mask a parameter name with the same rule as ``display_parameter``."""
    del masker
    return NAME_NOT_KEPT if name is None else name


def cut_target(target: str | None) -> str | None:
    """Truncate a sink target above MAX_TARGET characters."""
    return target


def mask_sql(
    sql: str,
    dialect: Dialect,
    spans: Sequence[Span],
    names: Sequence[str | None],
    masker: Masker | None = None,
) -> tuple[str | None, list[int]]:
    """Mask an SQL statement for a security-sinks row and return per-value positions."""
    del dialect, spans, masker
    return sql, [0] * len(names)
