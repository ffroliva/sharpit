"""Shared tests for deciding whether journal SQL can be read as a statement."""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import Literal

from sharpit.engine.collectors.insights.text import stable_hash
from sharpit.engine.sqltext import LEXER, MASK, UNSUPPORTED_STATEMENT, Dialect, Kind, is_select_fingerprint

UNREADABLE = frozenset({MASK, UNSUPPORTED_STATEMENT})
SET_OPERATION = re.compile(r"\b(union|intersect|except)\b", re.IGNORECASE)
# a quoted table name is masked to "?" in the journal, after its schema if that is not quoted
MASKED_NAME = r"(?:[\w$]+\s*\.\s*)*\?"
MASKED_READ = re.compile(rf"\b(?:from|join)\s+{MASKED_NAME}", re.IGNORECASE)
WRITE = re.compile(r"\s*(insert|update|delete|merge|replace)\b", re.IGNORECASE)
# a report reads every journaled text in the same order, so a cache smaller than the texts it reads never hits;
# an entry keeps its text, at most 20,000 characters, after the event is evicted
CACHED_TEXTS = 8_192
_MAX_CLASSIFY_LENGTH = 20_000
_TOK_WORD = 1
_TOK_LITERAL = 2
_TOK_QUOTED = 3
_TOK_SYMBOL = 4
_READ_FIRST = frozenset({"select", "with", "values", "show", "set", "savepoint", "release", "commit", "rollback"})
_WRITE_VERBS = frozenset(
    {"insert", "update", "delete", "merge", "replace", "truncate", "create", "alter", "drop", "grant", "revoke"}
)
_WRITE_WORDS = frozenset({"insert", "delete", "merge", "replace", "into"})
_UNKNOWN_WORDS = frozenset({"lock", "nextval", "setval", "lastval"})
_SAFE_BEFORE_PAREN = frozenset(
    {
        "select",
        "from",
        "join",
        "where",
        "and",
        "or",
        "not",
        "in",
        "on",
        "having",
        "values",
        "as",
        "case",
        "when",
        "then",
        "else",
        "exists",
        "any",
        "all",
        "some",
        "over",
        "partition",
        "by",
        "using",
        "cast",
        "union",
        "intersect",
        "except",
        "with",
        "distinct",
        "filter",
        "within",
        "group",
        "order",
        "limit",
        "offset",
        "set",
        "between",
        "like",
        "ilike",
        "is",
        "into",
        "returning",
        "lateral",
        "only",
        "recursive",
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "coalesce",
        "nullif",
    }
)


@dataclass(frozen=True, slots=True)
class SqlStatement:
    text: str
    fingerprint: str
    unreadable_or_compound: bool
    is_select: bool
    is_write: bool
    dml_verb: str | None
    readable: bool

    @property
    def normalized(self) -> str:
        """Built on each use: kept, it would be a second copy of every cached text."""
        return " ".join(self.text.split())


def readable(text: object) -> bool:
    return isinstance(text, str) and bool(text.strip()) and text not in UNREADABLE


def _strip_leading_comments(statement: str) -> str:
    i, length = 0, len(statement)
    while i < length:
        if statement[i].isspace():
            i += 1
        elif statement.startswith("--", i):
            newline = statement.find("\n", i + 2)
            i = length if newline < 0 else newline + 1
        elif statement.startswith("/*", i):
            end = statement.find("*/", i + 2)
            i = length if end < 0 else end + 2
        else:
            break
    return statement[i:]


@functools.lru_cache(maxsize=CACHED_TEXTS)
def read_statement(statement: str) -> SqlStatement:
    """Parse and classify a SQL statement string once, cached across kinds."""
    is_read = bool(statement.strip()) and statement not in UNREADABLE
    is_unreadable = not is_read or statement.endswith("…") or SET_OPERATION.search(statement) is not None
    fp = stable_hash(" ".join(statement.split()))
    stripped = _strip_leading_comments(statement)
    is_sel = is_select_fingerprint(stripped)
    write_match = WRITE.match(stripped)
    is_write = write_match is not None and not is_sel
    verb = write_match.group(1).lower() if write_match else None
    return SqlStatement(
        text=statement,
        fingerprint=fp,
        unreadable_or_compound=is_unreadable,
        is_select=is_sel,
        is_write=is_write,
        dml_verb=verb,
        readable=is_read,
    )


def is_unreadable_or_compound(statement: str) -> bool:
    """Whether statement is unreadable, truncated, or contains set operations."""
    return read_statement(statement).unreadable_or_compound


def _run_ok(sql: str, start: int, end: int, kind: Kind) -> bool:
    if kind is Kind.COMMENT:
        if not sql.startswith("/*", start):
            return True
        return (
            end - start >= 4
            and sql.endswith("*/", start, end)
            and not sql.startswith(("/*!", "/*M!"), start)
            and sql.find("/*", start + 2, end - 2) < 0
        )
    first = sql[start]
    if kind is Kind.LITERAL:
        if first in ("'", '"'):
            return end - start >= 2 and sql[end - 1] == first
        if first == "$":
            tag_end = sql.find("$", start + 1, end)
            tag = sql[start : tag_end + 1] if tag_end > start else ""
            return bool(tag) and end - start >= 2 * len(tag) and sql.endswith(tag, start, end)
        return True
    return first not in ('"', "`") or (end - start >= 2 and sql[end - 1] == first)


def _gap_tokens(sql: str, start: int, end: int, out: list[tuple[int, str]]) -> None:
    index = start
    while index < end:
        char = sql[index]
        if char.isspace():
            index += 1
        elif char.isalnum() or char in "_$":
            cursor = index + 1
            while cursor < end and (sql[cursor].isalnum() or sql[cursor] in "_$"):
                cursor += 1
            out.append((_TOK_WORD, sql[index:cursor].lower()))
            index = cursor
        else:
            out.append((_TOK_SYMBOL, char))
            index += 1


def _tokenize_sql(sql: str) -> list[tuple[int, str]] | None:
    scan = LEXER.scan(sql, Dialect.POSTGRESQL)
    if scan.cut >= 0:
        return None
    tokens: list[tuple[int, str]] = []
    cursor = 0
    for start, end, kind in scan.runs:
        if not _run_ok(sql, start, end, kind):
            return None
        if start > cursor:
            _gap_tokens(sql, cursor, start, tokens)
        if kind is Kind.LITERAL:
            tokens.append((_TOK_LITERAL, ""))
        elif kind is not Kind.COMMENT:
            tokens.append((_TOK_QUOTED, ""))
        cursor = end
    if cursor < len(sql):
        _gap_tokens(sql, cursor, len(sql), tokens)
    return tokens


def _check_structure(tokens: list[tuple[int, str]]) -> list[tuple[int, str]] | None:
    depth = 0
    last = len(tokens) - 1
    for index, token in enumerate(tokens):
        if token == (_TOK_SYMBOL, "("):
            depth += 1
        elif token == (_TOK_SYMBOL, ")"):
            depth -= 1
            if depth < 0:
                return None
        elif token == (_TOK_SYMBOL, ";"):
            if depth != 0 or index != last:
                return None
            return tokens[:index] or None
    return tokens if depth == 0 and tokens else None


def _is_for_locking(tokens: list[tuple[int, str]], index: int) -> bool:
    word = tokens[index][1]
    if word == "update":
        return (index >= 1 and tokens[index - 1] == (_TOK_WORD, "for")) or (
            index >= 3 and tokens[index - 3 : index] == [(_TOK_WORD, "for"), (_TOK_WORD, "no"), (_TOK_WORD, "key")]
        )
    if word == "share":
        return (index >= 1 and tokens[index - 1] == (_TOK_WORD, "for")) or (
            index >= 2 and tokens[index - 2 : index] == [(_TOK_WORD, "for"), (_TOK_WORD, "key")]
        )
    return False


def _token_effect(tokens: list[tuple[int, str]], index: int) -> Literal["read", "write", "unknown"]:
    kind, text = tokens[index]
    is_call = index + 1 < len(tokens) and tokens[index + 1] == (_TOK_SYMBOL, "(")
    if is_call and (kind == _TOK_QUOTED or (kind == _TOK_WORD and text not in _SAFE_BEFORE_PAREN)):
        return "unknown"
    if kind != _TOK_WORD:
        return "read"
    if text in _WRITE_WORDS:
        return "write"
    if text == "update":
        return "unknown" if _is_for_locking(tokens, index) else "write"
    if (
        (text == "share" and _is_for_locking(tokens, index))
        or text in _UNKNOWN_WORDS
        or (text == "next" and index + 1 < len(tokens) and tokens[index + 1] == (_TOK_WORD, "value"))
    ):
        return "unknown"
    return "read"


def _classify_tokens(tokens: list[tuple[int, str]]) -> Literal["read", "write", "unknown"]:
    head = 0
    while head < len(tokens) and tokens[head] == (_TOK_SYMBOL, "("):
        head += 1
    if head >= len(tokens) or tokens[head][0] != _TOK_WORD:
        return "unknown"
    first = tokens[head][1]
    if first in _WRITE_VERBS:
        return "write"
    if first not in _READ_FIRST:
        return "unknown"
    saw_unknown = False
    for index in range(head, len(tokens)):
        effect = _token_effect(tokens, index)
        if effect == "write":
            return "write"
        if effect == "unknown":
            saw_unknown = True
    return "unknown" if saw_unknown else "read"


@functools.lru_cache(maxsize=CACHED_TEXTS)
def classify_readonly(statement: str | None) -> Literal["read", "write", "unknown"]:
    """Classify a SQL statement for ``readonly-candidate-transaction``, reusing ``sqltext.LEXER``.

    Returns ``"read"`` only for a single well-formed query or session/transaction control statement without DML write
    words, locking clauses, sequence advances, or non-allowlisted function calls; ``"write"`` for definite writes; and
    ``"unknown"`` whenever the statement cannot be safely classified.
    """
    if (
        not isinstance(statement, str)
        or not statement.strip()
        or statement in UNREADABLE
        or "…" in statement
        or len(statement) > _MAX_CLASSIFY_LENGTH
    ):
        return "unknown"
    tokens = _tokenize_sql(statement)
    checked = _check_structure(tokens) if tokens else None
    return _classify_tokens(checked) if checked else "unknown"


def event_duration(event: dict[str, object]) -> int:
    """The event's duration in nanoseconds, or -1 when missing or negative."""
    duration = event.get("durationNanos")
    return duration if isinstance(duration, int) and duration >= 0 else -1


def event_call_site(event: dict[str, object]) -> str:
    """The event's call site string, or empty string when missing or non-string."""
    site = event.get("callSite")
    return site if isinstance(site, str) else ""


def event_start(event: dict[str, object]) -> int:
    """Monotonic start in nanoseconds (completedNanos - durationNanos), or 2**63 - 1 when unknown."""
    completed = event.get("completedNanos")
    duration = event.get("durationNanos")
    if isinstance(completed, int) and isinstance(duration, int) and completed >= 0 and duration >= 0:
        return completed - duration
    return 2**63 - 1
