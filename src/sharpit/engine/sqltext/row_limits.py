"""Lexical row-limit facts for ``paged-without-order`` (BootUI ``SqlRowLimits``).

Reads tokens from ``sqltext.LEXER.scan`` so strings, dollar quoting, quoted identifiers and comments follow the
package's dialect rules without a second SQL lexer.
"""

from __future__ import annotations

from dataclasses import dataclass

from sharpit.engine import sqltext
from sharpit.engine.sqltext.dialect import Dialect
from sharpit.engine.sqltext.lexer import Kind

MAX_SCAN_LENGTH = 20_000  # BootUI SqlStatementNormalizer.MAX_SCAN_LENGTH, matching lexer._MAX_SCAN_LENGTH

TOK_WORD = 1
TOK_LITERAL = 2
TOK_QUOTED_IDENTIFIER = 3
TOK_COMMENT = 4
TOK_SYMBOL = 5

_NON_JAVA_WHITESPACE = frozenset({"\u00a0", "\u2007", "\u202f"})
_OPERATOR_HEAD_CHARS = frozenset("?(:@$'\"-+~")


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


def _is_java_whitespace(char: str) -> bool:
    return char not in _NON_JAVA_WHITESPACE and (char.isspace() or "\x1c" <= char <= "\x1f")


def _is_identifier_char(char: str) -> bool:
    return ord(char) >= 128 or char.isalnum() or char in "_$"


def _strip_leading_whitespace(text: str) -> str:
    index = 0
    length = len(text)
    while index < length and _is_java_whitespace(text[index]):
        index += 1
    return text[index:]


def _without_leading_comments(sql: str) -> str:
    rest = _strip_leading_whitespace(sql)
    while True:
        if rest.startswith(("--", "#")):
            newline = rest.find("\n")
            end = len(rest) if newline < 0 else newline + 1
        elif rest.startswith("/*"):
            close = rest.find("*/", 2)
            end = len(rest) if close < 0 else close + 2
        else:
            return rest
        rest = _strip_leading_whitespace(rest[end:])


def _looks_like_query(sql: str) -> bool:
    head = _without_leading_comments(sql).lower()
    return head.startswith(("select", "with", "("))


def _may_be_an_operator(comment: str) -> bool:
    body = _strip_leading_whitespace(comment[1:])
    if not body:
        return False
    first = body[0]
    return first.isdigit() or first in _OPERATOR_HEAD_CHARS or "=" in body or "<" in body or ">" in body


def _closed_dollar_quote(text: str) -> bool:
    tag_end = text.find("$", 1)
    if tag_end < 0:
        return False
    tag = text[: tag_end + 1]
    return len(text) >= 2 * len(tag) and text.endswith(tag)


def _quoted_string_prefix(previous: _Token, start: int, text: str) -> bool:
    return (
        text[0] == "'" and previous.end == start and previous.kind == TOK_WORD and previous.text.lower() in ("q", "nq")
    )


def _literal_problem(text: str) -> str | None:
    first = text[0]
    if first in ("'", '"'):
        if text.count(first) % 2 != 0 or len(text) < 2:
            return "A string in the statement is never closed."
        if "\\" in text:
            return "A string holds a backslash, whose escape rules depend on the dialect."
        return None
    if first == "$" and not _closed_dollar_quote(text):
        return "A dollar-quoted string in the statement is never closed."
    return None


def _quoted_identifier_problem(text: str) -> str | None:
    first = text[0]
    closed = (
        (len(text) >= 2 and text.endswith("]")) if first == "[" else (len(text) >= 2 and text.count(first) % 2 == 0)
    )
    if not closed:
        return "A quoted name in the statement is never closed."
    if "\\" in text:
        return "A quoted name holds a backslash, whose escape rules depend on the dialect."
    return None


def _block_comment_problem(text: str) -> str | None:
    if len(text) < 4 or not text.endswith("*/"):
        return "A comment in the statement is never closed."
    if text.startswith(("/*!", "/*M!")):
        return "A MySQL or MariaDB executable comment may hold statement text."
    if text.find("/*", 2) >= 0:
        return "A comment in the statement is nested."
    return None


def _hash_comment_problem(text: str, sql: str, start: int) -> str | None:
    after_name = start > 0 and _is_identifier_char(sql[start - 1])
    followed_by_ws = len(text) == 1 or _is_java_whitespace(text[1])
    if after_name or not followed_by_ws:
        return "A # in the statement is not a comment."
    if _may_be_an_operator(text):
        return "A # in the statement may be PostgreSQL's operator rather than a MySQL comment."
    return None


def _problem(kind: int, text: str, sql: str, start: int) -> str | None:
    if kind == TOK_LITERAL:
        return _literal_problem(text)
    if kind == TOK_QUOTED_IDENTIFIER:
        return _quoted_identifier_problem(text)
    if kind == TOK_COMMENT:
        if text.startswith("/*"):
            return _block_comment_problem(text)
        if text[0] == "#":
            return _hash_comment_problem(text, sql, start)
        return None
    if kind == TOK_SYMBOL and text[0] == "#":
        return "A # in the statement is not a comment."
    return None


def _emit_gap_tokens(sql: str, start: int, end: int, out: list[_Token]) -> None:
    index = start
    while index < end:
        char = sql[index]
        if _is_java_whitespace(char):
            index += 1
            continue
        if _is_identifier_char(char):
            cursor = index + 1
            while cursor < end and not _is_java_whitespace(sql[cursor]) and _is_identifier_char(sql[cursor]):
                cursor += 1
            out.append(_Token(TOK_WORD, sql[index:cursor], index, cursor))
            index = cursor
        else:
            out.append(_Token(TOK_SYMBOL, char, index, index + 1))
            index += 1


def _run_token_kind(kind: Kind) -> int:
    if kind is Kind.COMMENT:
        return TOK_COMMENT
    if kind is Kind.LITERAL:
        return TOK_LITERAL
    return TOK_QUOTED_IDENTIFIER


def _collect_scan_tokens(sql: str, runs: tuple[tuple[int, int, Kind], ...]) -> list[_Token]:
    raw: list[_Token] = []
    cursor = 0
    for run_start, run_end, run_kind in runs:
        if run_start > cursor:
            _emit_gap_tokens(sql, cursor, run_start, raw)
        raw.append(_Token(_run_token_kind(run_kind), sql[run_start:run_end], run_start, run_end))
        cursor = run_end
    if cursor < len(sql):
        _emit_gap_tokens(sql, cursor, len(sql), raw)
    return raw


def _raw_tokens(sql: str, dialect: Dialect) -> tuple[list[_Token], str | None]:
    scan = sqltext.LEXER.scan(sql, dialect)
    runs = scan.uncut_runs if scan.cut >= 0 else scan.runs
    kept: list[_Token] = []
    for token in _collect_scan_tokens(sql, runs):
        reason = _problem(token.kind, token.text, sql, token.start)
        if reason is None and kept and _quoted_string_prefix(kept[-1], token.start, token.text):
            reason = "An Oracle alternative-quoted string, whose quotes this reader does not follow."
        if reason is not None:
            return [], reason
        if token.kind != TOK_COMMENT:
            kept.append(token)
    if scan.cut >= 0:
        return [], "The statement reads differently across dialect modes."
    return kept, None


def analyze(sql: str | None, dialect: Dialect = Dialect.POSTGRESQL) -> Analysis:
    """Analyse ``sql`` under ``dialect``; ``None`` or blank text is incomplete."""
    if sql is None or not _strip_leading_whitespace(sql):
        return Analysis.incomplete("There is no statement text.", False)
    if "…" in sql:
        return Analysis.incomplete("SQL Trace shortened the statement text.", _looks_like_query(sql))
    if len(sql) > MAX_SCAN_LENGTH:
        return Analysis.incomplete(
            f"The statement is longer than the {MAX_SCAN_LENGTH} characters sharpit reads.",
            _looks_like_query(sql),
        )
    try:
        tokens, reason = _raw_tokens(sql, dialect)
        if reason is not None:
            return Analysis.incomplete(reason, _looks_like_query(sql))
        if not tokens:
            return Analysis.incomplete("There is no statement text.", False)
        return Analysis.incomplete("The statement could not be analysed.", _looks_like_query(sql))
    except Exception:
        return Analysis.incomplete("The statement could not be analysed.", _looks_like_query(sql))
