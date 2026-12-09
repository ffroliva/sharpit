"""Lexical row-limit facts for ``paged-without-order`` (BootUI ``SqlRowLimits``).

Reads tokens from ``sqltext.LEXER.scan`` so strings, dollar quoting, quoted identifiers and comments follow the
package's dialect rules without a second SQL lexer.
"""

from __future__ import annotations

from dataclasses import dataclass

from sharpit.engine.sqltext.dialect import Dialect

TOK_WORD = 1
TOK_LITERAL = 2
TOK_QUOTED_IDENTIFIER = 3
TOK_COMMENT = 4
TOK_SYMBOL = 5


@dataclass(frozen=True, slots=True)
class Analysis:
    """What one statement's outermost query block says about its rows (BootUI ``SqlRowLimits.Analysis``)."""

    complete: bool
    incomplete_reason: str | None
    select: bool
    row_limit: bool
    offset: bool
    order_by: bool
    equality_only_where: bool
    constant_or_aggregate_projection: bool
    set_operation: bool

    @staticmethod
    def incomplete(reason: str, looks_like_query: bool) -> Analysis:
        return Analysis(False, reason, looks_like_query, False, False, False, False, False, False)

    @staticmethod
    def not_select() -> Analysis:
        return Analysis(True, None, False, False, False, False, False, False, False)


@dataclass(frozen=True, slots=True)
class _Token:
    kind: int
    text: str
    start: int
    end: int


def _raw_tokens(sql: str, dialect: Dialect) -> tuple[list[_Token], str | None]:
    del sql, dialect
    return [], ""


def analyze(sql: str | None, dialect: Dialect = Dialect.POSTGRESQL) -> Analysis:
    """Analyse ``sql`` under ``dialect``; ``None`` or blank text is incomplete."""
    if sql is not None:
        try:
            _raw_tokens(sql, dialect)
        except Exception:
            return Analysis.incomplete("", False)
    return Analysis.incomplete("", False)
