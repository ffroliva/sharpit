"""Lexical row-limit facts for ``paged-without-order`` and ``large-result-set`` (BootUI ``SqlRowLimits``).

Reads tokens from ``sqltext.LEXER.scan`` so strings, dollar quoting, quoted identifiers and comments follow the
package's dialect rules without a second SQL lexer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from sharpit.engine import sqltext
from sharpit.engine.sqltext.dialect import Dialect
from sharpit.engine.sqltext.lexer import Kind

MAX_SCAN_LENGTH = 20_000  # BootUI SqlStatementNormalizer.MAX_SCAN_LENGTH, matching lexer._MAX_SCAN_LENGTH

_EMPTY = "There is no statement text."
_HASH_SYMBOL = "A # in the statement is not a comment."
_UNBALANCED = "The statement's parentheses do not balance."

UNREADABLE_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "unreadable:empty": _EMPTY,
        "unreadable:shortened": "SQL Trace shortened the statement text.",
        "unreadable:too-long": f"The statement is longer than the {MAX_SCAN_LENGTH} characters sharpit reads.",
        "unreadable:unclosed-string": "A string in the statement is never closed.",
        "unreadable:backslash-string": "A string holds a backslash, whose escape rules depend on the dialect.",
        "unreadable:unclosed-dollar": "A dollar-quoted string in the statement is never closed.",
        "unreadable:unclosed-name": "A quoted name in the statement is never closed.",
        "unreadable:backslash-name": "A quoted name holds a backslash, whose escape rules depend on the dialect.",
        "unreadable:unclosed-comment": "A comment in the statement is never closed.",
        "unreadable:executable-comment": "A MySQL or MariaDB executable comment may hold statement text.",
        "unreadable:nested-comment": "A comment in the statement is nested.",
        "unreadable:hash-symbol": _HASH_SYMBOL,
        "unreadable:hash-operator": "A # in the statement may be PostgreSQL's operator rather than a MySQL comment.",
        "unreadable:oracle-quote": "An Oracle alternative-quoted string, whose quotes this reader does not follow.",
        "unreadable:dialect-cut": "The statement reads differently across dialect modes.",
        "unreadable:unbalanced-parens": _UNBALANCED,
        "unreadable:multiple-statements": "The text holds more than one statement.",
        "unreadable:leading-paren": "The statement starts with a parenthesis.",
        "unreadable:missing-after-with": "The statement after its WITH clause was not found.",
        "unreadable:top-percent": "TOP ... PERCENT is not a row count.",
        "unreadable:limit-count": "The LIMIT count is not a plain number or bind.",
        "unreadable:top-count": "The TOP count is not a plain number or bind.",
        "unreadable:fetch-count": "The FETCH row count is not a plain number or bind.",
        "unreadable:fetch-clause": "The FETCH clause is not FETCH FIRST|NEXT n ROWS ONLY or WITH TIES.",
        "unreadable:error": "The statement could not be analysed.",
    }
)
ROW_LIMIT_NON_NULL_VALUES: frozenset[str] = frozenset({"paged", "set-operation", *UNREADABLE_REASONS})
ROW_LIMIT_VALUES: frozenset[str | None] = frozenset({None, *ROW_LIMIT_NON_NULL_VALUES})
_REASON_CODES: Mapping[str, str] = MappingProxyType({reason: code for code, reason in UNREADABLE_REASONS.items()})

TOK_WORD = 1
TOK_LITERAL = 2
TOK_QUOTED_IDENTIFIER = 3
TOK_COMMENT = 4
TOK_SYMBOL = 5

_NON_JAVA_WHITESPACE = frozenset({"\u00a0", "\u2007", "\u202f"})
_OPERATOR_HEAD_CHARS = frozenset("?(:@$'\"-+~")
_MAIN_KEYWORDS = frozenset({"select", "insert", "update", "delete", "merge", "values"})
_SET_OPERATORS = frozenset({"union", "intersect", "except"})
_AFTER_WHERE = frozenset(
    {
        "group",
        "having",
        "order",
        "limit",
        "offset",
        "fetch",
        "window",
        "for",
        "qualify",
        "returning",
        "option",
        "union",
        "intersect",
        "except",
    }
)
_JAVA_LONG_MIN = -(1 << 63)
_JAVA_LONG_MAX = (1 << 63) - 1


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
    reads_by_keys: bool = False  # sharpit only: see ``_Reader._reads_by_keys``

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

    def lower(self) -> str:
        return self.text.lower()

    def word(self, keyword: str) -> bool:
        return self.kind == TOK_WORD and self.text.lower() == keyword

    def symbol(self, char: str) -> bool:
        return self.kind == TOK_SYMBOL and self.text == char

    def literal(self) -> bool:
        return self.kind == TOK_LITERAL

    def number(self, expected: int) -> bool:
        if self.kind != TOK_LITERAL or not _only_digits(self.text):
            return False
        value = int(self.text)
        return _JAVA_LONG_MIN <= value <= _JAVA_LONG_MAX and value == expected


class _UnreadableError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _BlockFlags:
    set_operation: bool = False
    order_by: bool = False
    row_limit: bool = False
    offset: bool = False
    where: int = -1


def _only_digits(text: str) -> bool:
    return bool(text) and all(char.isdigit() for char in text)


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
        return _HASH_SYMBOL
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
        return _HASH_SYMBOL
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


class _Reader:
    """Reads the keywords of one statement's outermost query block (BootUI ``SqlRowLimits.Reader``)."""

    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.size = len(tokens)
        self.depth = [0] * self.size

    def read(self) -> Analysis:
        if self.size == 0:
            return Analysis.incomplete(_EMPTY, False)
        measured = self._measure_depths_and_end()
        if isinstance(measured, Analysis):
            return measured
        head = self.tokens[0]
        if head.symbol("("):
            return Analysis.incomplete("The statement starts with a parenthesis.", True)
        main = 0
        if head.word("with"):
            main = self._find_cte_main(measured)
            if main < 0:
                return Analysis.incomplete("The statement after its WITH clause was not found.", True)
        if not self.tokens[main].word("select"):
            return Analysis.not_select()
        return self._block(main, measured)

    def _measure_depths_and_end(self) -> int | Analysis:
        open_parens = 0
        end = self.size
        for index, token in enumerate(self.tokens):
            if token.symbol(")"):
                open_parens -= 1
                if open_parens < 0:
                    return Analysis.incomplete(_UNBALANCED, True)
            self.depth[index] = open_parens
            if token.symbol("("):
                open_parens += 1
            elif token.symbol(";") and open_parens == 0:
                if index + 1 < self.size:
                    return Analysis.incomplete("The text holds more than one statement.", True)
                end = index
        if open_parens != 0:
            return Analysis.incomplete(_UNBALANCED, True)
        return end

    def _find_cte_main(self, last: int) -> int:
        for index in range(1, last):
            if (
                self.depth[index] == 0
                and self.tokens[index].kind == TOK_WORD
                and self.tokens[index].lower() in _MAIN_KEYWORDS
            ):
                return index
        return -1

    def _block(self, main: int, last: int) -> Analysis:
        flags = _BlockFlags()
        for index in range(main + 1, last):
            if self.depth[index] != 0 or self.tokens[index].kind != TOK_WORD:
                continue
            if index > 0 and self.tokens[index - 1].symbol("."):
                continue
            self._apply_keyword(flags, index, last)
        projection, top_limit = self._projection_after_top(main + 1, last)
        row_limit = flags.row_limit or top_limit
        constant_or_aggregate = projection < last and self._constant_or_aggregate(projection, last)
        equality_only = flags.where >= 0 and self._equality_only_where(flags.where + 1, last)
        return Analysis(
            True,
            None,
            True,
            row_limit,
            flags.offset,
            flags.order_by,
            equality_only,
            constant_or_aggregate,
            flags.set_operation,
            # with no WHERE this starts at the statement's first keyword, which is no selected column
            not flags.set_operation and self._reads_by_keys(projection, flags.where + 1, last),
        )

    def _apply_keyword(self, flags: _BlockFlags, index: int, last: int) -> None:
        word = self.tokens[index].lower()
        if word in _SET_OPERATORS:
            flags.set_operation = True
        elif word == "where" and flags.where < 0:
            flags.where = index
        elif word == "order" and self._is_order_by(index, last):
            flags.order_by = True
        elif word == "limit":
            self._apply_limit(flags, index, last)
        elif word == "offset":
            self._apply_offset(flags, index, last)
        elif word == "fetch":
            self._apply_fetch(flags, index, last)

    def _is_order_by(self, index: int, last: int) -> bool:
        if index + 1 < last and self.tokens[index + 1].word("by"):
            return True
        return index + 2 < last and self.tokens[index + 1].word("siblings") and self.tokens[index + 2].word("by")

    def _apply_limit(self, flags: _BlockFlags, index: int, last: int) -> None:
        limit = self._limit(index, last)
        if limit is not None:
            flags.row_limit = flags.row_limit or (not limit[0])
            flags.offset = flags.offset or limit[1]

    def _apply_offset(self, flags: _BlockFlags, index: int, last: int) -> None:
        value_end = self._value(index + 1, last)
        if value_end > 0:
            flags.offset = flags.offset or (not self._literal_is(index + 1, value_end, 0))

    def _apply_fetch(self, flags: _BlockFlags, index: int, last: int) -> None:
        single = self._fetch(index, last)
        if single is not None:
            flags.row_limit = flags.row_limit or (not single)

    def _projection_after_top(self, start: int, last: int) -> tuple[int, bool]:
        projection = start
        while projection < last and (self.tokens[projection].word("distinct") or self.tokens[projection].word("all")):
            projection += 1
        if projection >= last or not self.tokens[projection].word("top"):
            return projection, False
        value_end = self._plain_count(projection + 1, last, "TOP")
        row_limit = not self._literal_is(projection + 1, value_end, 1)
        projection = value_end
        if projection < last and self.tokens[projection].word("percent"):
            raise _UnreadableError("TOP ... PERCENT is not a row count.")
        if projection + 1 < last and self.tokens[projection].word("with") and self.tokens[projection + 1].word("ties"):
            projection += 2
        return projection, row_limit

    def _constant_or_aggregate(self, index: int, last: int) -> bool:
        cursor = index
        while cursor < last and self.tokens[cursor].symbol("("):
            cursor += 1
        if cursor >= last:
            return False
        first = self.tokens[cursor]
        if first.literal() or first.word("null"):
            return True
        return (
            (first.word("count") or first.word("exists")) and cursor + 1 < last and self.tokens[cursor + 1].symbol("(")
        )

    def _limit(self, index: int, last: int) -> tuple[bool, bool] | None:
        nxt = index + 1
        if nxt < last and (self.tokens[nxt].word("all") or self.tokens[nxt].word("null")):
            return None
        first_end = self._plain_count(nxt, last, "LIMIT")
        if first_end < last and self.tokens[first_end].symbol(","):
            second_end = self._plain_count(first_end + 1, last, "LIMIT")
            return self._literal_is(first_end + 1, second_end, 1), not self._literal_is(nxt, first_end, 0)
        return self._literal_is(nxt, first_end, 1), False

    def _fetch(self, index: int, last: int) -> bool | None:
        nxt = index + 1
        if nxt >= last or not (self.tokens[nxt].word("first") or self.tokens[nxt].word("next")):
            return None
        cursor = nxt + 1
        value_end = self._value(cursor, last)
        if value_end > 0:
            single = self._literal_is(cursor, value_end, 1)
            cursor = self._skip_type_cast(value_end, last)
        elif cursor < last and not self._is_row_word(cursor):
            raise _UnreadableError("The FETCH row count is not a plain number or bind.")
        else:
            single = True
        if cursor + 1 < last and self._is_row_word(cursor) and self._is_only_or_with(cursor + 1):
            return single
        raise _UnreadableError("The FETCH clause is not FETCH FIRST|NEXT n ROWS ONLY or WITH TIES.")

    def _is_row_word(self, index: int) -> bool:
        return self.tokens[index].word("row") or self.tokens[index].word("rows")

    def _is_only_or_with(self, index: int) -> bool:
        return self.tokens[index].word("only") or self.tokens[index].word("with")

    def _skip_type_cast(self, cursor: int, last: int) -> int:
        if (
            cursor + 2 < last
            and self.tokens[cursor].symbol(":")
            and self.tokens[cursor + 1].symbol(":")
            and self.tokens[cursor + 2].kind == TOK_WORD
        ):
            return cursor + 3
        return cursor

    def _plain_count(self, index: int, last: int, clause: str) -> int:
        end = self._value(index, last)
        after = self._skip_type_cast(end, last) if end > 0 and clause == "LIMIT" else end
        continued = (
            clause == "LIMIT"
            and after > 0
            and after < last
            and self.tokens[after].kind == TOK_SYMBOL
            and not self.tokens[after].symbol(",")
        )
        if end < 0 or continued:
            raise _UnreadableError(f"The {clause} count is not a plain number or bind.")
        return after

    def _literal_is(self, start: int, end: int, expected: int) -> bool:
        left, right = start, end
        while right - left >= 3 and self.tokens[left].symbol("(") and self.tokens[right - 1].symbol(")"):
            left += 1
            right -= 1
        return right - left == 1 and self.tokens[left].number(expected)

    def _dbapi_bind_end(self, index: int, last: int) -> int:
        token = self.tokens[index]
        if not token.symbol("%") or index + 1 >= last:
            return -1
        nxt = self.tokens[index + 1]
        if token.end != nxt.start:
            return -1
        if nxt.kind == TOK_WORD and nxt.text == "s":
            return index + 2
        if index + 4 >= last or not nxt.symbol("("):
            return -1
        name, close, spec = self.tokens[index + 2], self.tokens[index + 3], self.tokens[index + 4]
        contiguous = nxt.end == name.start and name.end == close.start and close.end == spec.start
        if contiguous and name.kind in (TOK_WORD, TOK_LITERAL) and close.symbol(")") and spec.text == "s":
            return index + 5
        return -1

    def _value(self, index: int, last: int) -> int:
        if index >= last:
            return -1
        token = self.tokens[index]
        if token.literal():
            return index + 1
        if token.symbol("?"):
            return self._question_mark_end(index, last)
        if token.kind == TOK_WORD and len(token.text) > 1 and token.text[0] == "$" and _only_digits(token.text[1:]):
            return index + 1
        if (token.symbol(":") or token.symbol("@")) and index + 1 < last and self.tokens[index + 1].kind == TOK_WORD:
            return index + 2
        dbapi = self._dbapi_bind_end(index, last)
        if dbapi > 0:
            return dbapi
        if token.symbol("("):
            inner = self._value(index + 1, last)
            return inner + 1 if 0 < inner < last and self.tokens[inner].symbol(")") else -1
        return -1

    def _question_mark_end(self, index: int, last: int) -> int:
        numbered = index + 1 < last and self.tokens[index + 1].literal() and _only_digits(self.tokens[index + 1].text)
        return index + 2 if numbered else index + 1

    def _equality_term_end(self, cursor: int, last: int) -> int:
        col_end = self._column(cursor, last)
        if col_end < 0 or col_end >= last or not self.tokens[col_end].symbol("="):
            return -1
        value_start = col_end + 1
        signed = value_start < last and (self.tokens[value_start].symbol("-") or self.tokens[value_start].symbol("+"))
        if signed:
            value_start += 1
        value_end = self._value(value_start, last)
        if value_end < 0 or (signed and not self.tokens[value_start].literal()):
            return -1
        return self._skip_type_cast(value_end, last)

    def _equality_only_where(self, start: int, last: int) -> bool:
        cursor = start
        open_parens = 0
        while True:
            while cursor < last and self.tokens[cursor].symbol("("):
                open_parens += 1
                cursor += 1
            term_end = self._equality_term_end(cursor, last)
            if term_end < 0:
                return False
            cursor = term_end
            while open_parens > 0 and cursor < last and self.tokens[cursor].symbol(")"):
                open_parens -= 1
                cursor += 1
            if cursor >= last or self._ends_where(cursor):
                return open_parens == 0
            if not self.tokens[cursor].word("and"):
                return False
            cursor += 1

    def _reads_by_keys(self, projection: int, start: int, last: int) -> bool:
        """Whether WHERE requires the first selected columns to be ``IN`` a list of values, as an eager load does."""
        keys, cursor = self._key_columns(start, last) if start < last else ([], start)
        if not self._selects_first(keys, projection, last):
            return False
        if cursor + 1 >= last or not self.tokens[cursor].word("in") or not self.tokens[cursor + 1].symbol("("):
            return False
        value = cursor + 2
        while self.tokens[value].symbol("(") or self.tokens[value].word("values"):
            value += 1
        if self._value(value, last) < 0:
            return False
        rest = next(index for index in range(value, last) if self.depth[index] == 0) + 1
        if rest < last and not self.tokens[rest].word("and") and not self._ends_where(rest):
            return False
        return not any(self.depth[index] == 0 and self.tokens[index].word("or") for index in range(rest, last))

    def _key_columns(self, start: int, last: int) -> tuple[list[str], int]:
        """The text of ``a`` or of each column of ``(a, b)`` at ``start``, and the index after them."""
        if not self.tokens[start].symbol("("):
            end = self._column(start, last)  # -1 for no column: the text up to there equals no selected column
            return [self._text(start, end)], end
        keys: list[str] = []
        cursor = start
        while not self.tokens[cursor].symbol(")"):
            end = self._column(cursor + 1, last)
            if end < 0 or not (self.tokens[end].symbol(",") or self.tokens[end].symbol(")")):
                return [], start
            keys.append(self._text(cursor + 1, end))
            cursor = end
        return keys, cursor + 1

    def _selects_first(self, keys: list[str], projection: int, last: int) -> bool:
        cursor = projection
        for key in keys:
            end = self._column(cursor, last)
            if self._text(cursor, end) != key:
                return False
            labelled = self.tokens[end].word("as")
            cursor = end + (3 if labelled else 1)  # past the label and the comma
        return True

    def _text(self, start: int, end: int) -> str:
        return "".join(token.text for token in self.tokens[start:end])

    def _ends_where(self, index: int) -> bool:
        token = self.tokens[index]
        return self.depth[index] == 0 and token.kind == TOK_WORD and token.lower() in _AFTER_WHERE

    def _column(self, index: int, last: int) -> int:
        cursor = index
        while cursor < last:
            if self.tokens[cursor].kind not in (TOK_WORD, TOK_QUOTED_IDENTIFIER):
                return -1
            cursor += 1
            if cursor + 1 < last and self.tokens[cursor].symbol("."):
                cursor += 1
                continue
            return cursor
        return -1


def analyze(sql: str | None, dialect: Dialect = Dialect.POSTGRESQL) -> Analysis:
    """Analyse ``sql`` under ``dialect``; ``None`` or blank text is incomplete."""
    if sql is None or not _strip_leading_whitespace(sql):
        return Analysis.incomplete(_EMPTY, False)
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
        return _Reader(tokens).read()
    except _UnreadableError as exc:
        return Analysis.incomplete(exc.reason, True)
    except Exception:
        return Analysis.incomplete("The statement could not be analysed.", _looks_like_query(sql))


def shortened_verdict(sql: str) -> str | None:
    """Capture-time verdict when SQL Trace shortened ``sql``."""
    return "unreadable:shortened" if _looks_like_query(sql) else None


def verdict(analysis: Analysis) -> str | None:
    """Closed-set verdict code for ``analysis`` (BootUI ``PagedWithoutOrder.candidate`` without ``PREPARATION``)."""
    if not analysis.complete:
        return _REASON_CODES.get(analysis.incomplete_reason or "", "unreadable:error") if analysis.select else None
    if not analysis.select:
        return None
    if analysis.set_operation:
        return "set-operation"
    paged = (
        analysis.row_limit
        and not analysis.order_by
        and not analysis.constant_or_aggregate_projection
        and (analysis.offset or not analysis.equality_only_where)
    )
    return "paged" if paged else None
