"""Shared tests for deciding whether journal SQL can be read as a statement."""

from __future__ import annotations

import functools
import re
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Literal

from sharpit.engine.collectors.insights.text import stable_hash
from sharpit.engine.sqltext import MASK, UNSUPPORTED_STATEMENT, is_select_fingerprint

UNREADABLE = frozenset({MASK, UNSUPPORTED_STATEMENT})
SET_OPERATION = re.compile(r"\b(union|intersect|except)\b", re.IGNORECASE)
# a quoted table name is masked to "?" in the journal, after its schema if that is not quoted
MASKED_NAME = r"(?:[\w$]+\s*\.\s*)*\?"
MASKED_READ = re.compile(rf"\b(?:from|join)\s+{MASKED_NAME}", re.IGNORECASE)
WRITE = re.compile(r"\s*(insert|update|delete|merge|replace)\b", re.IGNORECASE)
# a report reads every journaled text in the same order, so a cache smaller than the texts it reads never hits;
# an entry keeps its text, at most 20,000 characters, after the event is evicted
CACHED_TEXTS = 8_192

# What ``classify_readonly`` accepts. The words are SQL's own, read the same by PostgreSQL, MySQL and SQLite.
_READ_FIRST = frozenset({"select", "with", "values", "show", "savepoint", "release"})
_WRITE_FIRST = frozenset(
    {"insert", "update", "delete", "merge", "replace", "truncate", "create", "alter", "drop", "grant", "revoke"}
)
_WRITE_ANYWHERE = re.compile(r"\b(?:insert|delete|merge|into)\b|(?<!\bfor )(?<!\bkey )\bupdate\b", re.IGNORECASE)
_NEVER_IN_A_READ = frozenset({"insert", "update", "delete", "merge", "into", "for", "lock", "nextval"})
_OPERATORS = frozenset({"=", "<", ">", "<=", ">=", "<>", "!=", "+", "-", "*", "/", "%", "%%", "||", "->", "->>"})
# reserved words, so "(" after one is never a call
_OPENS_GROUP = frozenset({
    "select", "from", "join", "where", "and", "or", "not", "in", "on", "having", "values", "as", "case", "when", "then",
    "else", "exists", "using", "union", "distinct",
})  # fmt: skip
# words that a function can be named, so "(" after one is no call only behind one of these
_OPENS_GROUP_BEHIND: dict[str, AbstractSet[str]] = {
    "over": frozenset({")"}),
    "filter": frozenset({")"}),
    "by": frozenset({"order", "group", "partition"}),
    "any": _OPERATORS,
    "all": _OPERATORS | {"union"},
    "varying": frozenset({"character"}),
    **dict.fromkeys(("varchar", "char", "character", "numeric", "decimal", "timestamp", "time"), {"::", "as"}),
}
_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "coalesce", "nullif", "cast"})
_TYPES = frozenset({
    "varchar", "char", "character", "numeric", "decimal", "timestamp", "time", "integer", "int", "bigint", "smallint",
    "signed", "unsigned", "text", "boolean", "real", "float", "double", "date", "datetime", "interval", "uuid", "json",
    "jsonb", "bytea", "binary",
})  # fmt: skip
_BEFORE_VALUE = (
    _OPENS_GROUP
    | _OPENS_GROUP_BEHIND.keys()
    | _OPERATORS
    | {"(", ",", "like", "ilike", "escape", "between", "limit", "offset", "is", "date", "time", "timestamp", "interval"}
    | {"zone", "first", "next"}
)
_QUOTED_NAME = r'"(?:[^"]|"")+"|`[^`]+`'
_BOUND = r"%\(\w+\)s(?!\w)|%s(?!\w)|:(?!\d)\w+"  # %(name)s, %s, :name
_TOKENS = re.compile(
    rf"""[ \t\r\n]*(?:
        (?P<value>{_BOUND}|\$\d+(?!\w)|\?)
        |(?P<quoted>{_QUOTED_NAME})
        |(?P<word>[^\W\d][\w$]*)
        |(?P<symbol>::|(?:(?!{_BOUND})[-+*/%<>=!|~&^@:])+|[(),.])
    )""",
    re.VERBOSE,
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


def _tokens(statement: str) -> list[str] | None:
    """The statement's words, symbols, values (``?``) and quoted names (``"``); ``None`` when any character is none of
    them. A name glued to its ``(`` is ``name(``: with a space between, MySQL reads a function of the application."""
    tokens: list[str] = []
    at, end = 0, len(statement)
    while at < end:
        if (match := _TOKENS.match(statement, at)) is None:
            return None
        at = match.end()
        if (word := match["word"]) is not None:
            tokens.append(word.lower())
            if statement.startswith("(", at) and tokens[-1] in _AGGREGATES:
                tokens[-1] += "("
        else:
            tokens.append("?" if match["value"] else '"' if match["quoted"] else match["symbol"])
    return tokens


def _opens_group(before: str, behind: str) -> bool:
    """Whether ``(`` after ``before``, itself after ``behind``, is a group or a function that only reads."""
    if before.endswith("("):  # an opened group, or a listed function: with a schema it is another one
        return before == "(" or behind != "."
    return before in _OPENS_GROUP | _OPERATORS | {"", ","} or behind in _OPENS_GROUP_BEHIND.get(before, ())


def _only_reads(tokens: list[str]) -> bool:
    """Whether every token is one that a read can have where it stands; anything not listed is no proof."""
    opened: list[str] = []
    behind = before = ""
    for part in tokens:
        if before == "::" or (before == "as" and opened and opened[-1] == "cast("):
            allowed = part in _TYPES  # any other type may have a cast that calls a function
        elif part == "(":
            allowed = _opens_group(before, behind)
            opened.append(before)
        elif part == ")":
            if not opened:
                return False
            opened.pop()
            allowed = True
        elif part == "?":
            allowed = before in _BEFORE_VALUE  # elsewhere it hides a name, or what was cut
        elif part == ".":
            allowed = before == '"' or before.isidentifier()
        elif part in {",", "::", '"'} or part in _OPERATORS:
            allowed = True
        else:
            allowed = part not in _NEVER_IN_A_READ and (part[0].isalpha() or part[0] == "_")
        if not allowed:
            return False
        behind, before = before, part
    return not opened


@functools.lru_cache(maxsize=CACHED_TEXTS)
def classify_readonly(statement: str | None, partial: bool) -> Literal["read", "write", "unknown"]:
    """What a statement does, as far as the text the journal stored can prove it.

    That text shows ``?`` for a literal, and under ``MASKED`` for a ``"quoted"`` name too; it has no comments, though
    MySQL runs what stands in ``/*! */``; and it can be cut or masked. ``partial`` says that the statement had such a
    part. So ``"read"`` needs every token to be a listed one, ``"write"`` a word that only a write has, and the rest is
    ``"unknown"``: a call the list does not name, a lock, ``SET`` (a rollback undoes it), or a text that is not whole.
    """
    if not isinstance(statement, str) or statement in UNREADABLE:
        return "unknown"
    text = statement.strip().removesuffix(";")
    first = re.match(r"[\s(]*(\w*)", text)
    head = first[1].lower() if first else ""
    if head in _WRITE_FIRST:
        return "write"
    if head not in _READ_FIRST:
        return "unknown"
    if not partial and (tokens := _tokens(text.rstrip())) is not None and _only_reads(tokens):
        return "read"
    named = re.sub(_QUOTED_NAME, "?", text)
    return "write" if ";" not in named and _WRITE_ANYWHERE.search(named) else "unknown"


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
