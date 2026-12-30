"""What a statement can do to the database, judged on the statement as the application sent it.

The journal's text is no evidence for this: its literals and some names are ``?``, it has no comments, though MySQL runs
what stands in ``/*! */``, and it can be cut or masked. So the recorder asks once per statement and dialect, while it
holds the raw text, and only the answer is kept.

``"read"`` needs every token to be one that a read can hold where it stands, in the statement's own dialect; ``"write"``
needs a word that only a write has. The rest is ``"unknown"``: a call that the list does not name, a lock, ``SET`` (a
rollback undoes it), a literal whose end depends on a server setting. An application can still define a function, a cast
or an operator of its own under a listed name, which no statement shows.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from typing import Literal, NamedTuple

from sharpit.engine.sqltext.dialect import Dialect
from sharpit.engine.sqltext.row_limits import MAX_SCAN_LENGTH

type Effect = Literal["read", "write", "unknown"]

_DIGITS = re.compile(r"\d+", re.ASCII)
_READ_FIRST = frozenset({"select", "with", "values", "show", "savepoint", "release"})
_WRITE_FIRST = frozenset(
    {"insert", "update", "delete", "merge", "replace", "truncate", "create", "alter", "drop", "grant", "revoke"}
)
_CTE_WRITE = frozenset({"insert", "update", "delete", "merge", "replace"})
_NEVER_IN_A_READ = _CTE_WRITE | {"into", "for", "lock", "nextval", ";"}
_OPERATORS = frozenset({"=", "<", ">", "<=", ">=", "<>", "!=", "+", "-", "*", "/", "%", "%%", "||", "->", "->>"})
_NOT_WRITE_TARGET = frozenset({"(", ")", ","}) | _OPERATORS
# reserved words that no function can have as its name, unless a schema stands before it
_OPENS_GROUP = frozenset({
    "select", "from", "where", "and", "or", "not", "in", "on", "having", "values", "as", "case", "when", "then", "else",
    "exists", "using", "union", "distinct",
})  # fmt: skip
# words that a function can have as its name, so "(" after one is no call only behind one of these
_OPENS_GROUP_BEHIND: dict[str, AbstractSet[str]] = {
    "over": frozenset({")"}),
    "filter": frozenset({")"}),
    "by": frozenset({"order", "group", "partition"}),
    "any": _OPERATORS,
    "all": _OPERATORS | {"union"},
    "varying": frozenset({"character"}),
    "join": frozenset({"inner", "left", "right", "full", "outer", "cross", "natural"}),
    **dict.fromkeys(
        ("varchar", "char", "character", "numeric", "decimal", "timestamp", "time"), frozenset({"::", "as"})
    ),
}
_BEFORE_VALUE = (
    _OPENS_GROUP
    | _OPENS_GROUP_BEHIND.keys()
    | _OPERATORS
    | {"(", ",", "like", "ilike", "escape", "between", "limit", "offset", "is", "date", "time", "timestamp", "interval"}
    | {"zone", "first", "next"}
)

# A client-side driver writes a quoted value where a placeholder stands, in a literal or a comment too: only a doubled
# ``%``, or one that begins no conversion, is a letter there.
_PERCENT = r"%%|%(?![-+\ \#0-9.*]*[A-Za-z(])"
_GAP = rf"""(?:
    [ \t\r\n]
    |/\*(?![!+]|[Mm]!)(?:[^*/%]|\*(?!/)|/(?!\*)|{_PERCENT})*+\*/
    |--(?=[ \t\n]|\Z)(?:[^\r\n%]|{_PERCENT})*+(?=\n|\Z)
)*+"""
_STRING = rf"'(?:[^'\\%]|''|{_PERCENT})*+'"
_BOUND = r"%\(\w+\)s(?!\w)|%s(?!\w)|\?"


def _tokens_of(strings: str, bound: str, names: str, symbols: str = r"-+*/%<>=!|~&^@\#") -> re.Pattern[str]:
    return re.compile(
        rf"""{_GAP}(?:
            (?P<value>{bound}|{strings}|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?(?![\w$.]))
            |(?P<quoted>{names})
            |(?P<word>[^\W\d][\w$]*)
            |(?P<symbol>::|(?:(?!{bound}|--|/\*)[{symbols}])+|[(),.;])
            |(?P<end>\Z)
        )""",
        re.VERBOSE,
    )


class _Rules(NamedTuple):
    """What one database reads its own way."""

    tokens: re.Pattern[str]
    functions: AbstractSet[str]  # its own, which only read
    types: AbstractSet[str]  # its own: a cast to any other type can call a function
    not_groups: AbstractSet[str] = frozenset()  # words of ``_OPENS_GROUP_BEHIND`` that are a plain name here
    schema: str | None = None  # the one that holds its own functions


_FUNCTIONS = frozenset({
    "count", "sum", "avg", "min", "max", "coalesce", "nullif", "cast", "lower", "upper", "length", "row_number",
})  # fmt: skip
_RULES = {
    Dialect.POSTGRESQL: _Rules(
        _tokens_of(_STRING, rf"{_BOUND}|\$[0-9]+(?!\w)", rf'"(?:[^"%]|""|{_PERCENT})++"'),
        _FUNCTIONS | {"now"},
        frozenset({
            "varchar", "char", "character", "numeric", "decimal", "timestamp", "time", "integer", "int", "bigint",
            "smallint", "text", "boolean", "real", "float", "date", "interval", "uuid", "json", "jsonb", "bytea",
        }),
        schema="pg_catalog",
    ),
    Dialect.MYSQL_FAMILY: _Rules(  # "..." is a string or, by a server setting, a name; "#" starts a comment
        _tokens_of(_STRING, _BOUND, rf'"(?:[^"\\%]|""|{_PERCENT})*+"|`(?:[^`%]|``|{_PERCENT})++`', r"-+*/%<>=!|~&^@"),
        _FUNCTIONS | {"now", "concat"},
        frozenset({
            "char", "decimal", "time", "signed", "unsigned", "date", "datetime", "json", "binary", "float", "double",
            "real",
        }),
    ),
    Dialect.SQLITE: _Rules(  # its parameters never become part of the text
        _tokens_of(
            r"'(?:[^']|'')*+'", r"\?[0-9]*+(?!\w)|[:@$][^\W\d]\w*+", r'"(?:[^"]|"")*+"|`(?:[^`]|``)*+`|\[[^\]]*+\]'
        ),
        _FUNCTIONS,
        frozenset({
            "varchar", "char", "character", "numeric", "decimal", "timestamp", "time", "integer", "int", "bigint",
            "smallint", "text", "boolean", "real", "float", "double", "date", "datetime", "json", "blob",
        }),
        not_groups=frozenset({"any"}),
    ),
}  # fmt: skip


_FIXED_TOKENS: dict[str | None, str] = {"value": "?", "quoted": '"'}
_READ_PUNCTUATION = frozenset({",", "::", '"'}) | _OPERATORS


def _word_token(word: str, functions: AbstractSet[str], glued: bool) -> str:
    if word.isascii():  # a database folds ASCII letters only
        word = word.lower()
    return f"{word}(" if glued and word in functions else word


def _tokenize(sql: str, rules: _Rules) -> tuple[list[str], bool]:
    """The statement's words, symbols, values (``?``) and quoted names (``"``), and whether they are all of it. A listed
    function glued to its ``(`` is ``name(``: with a space between, MySQL reads a function of the application."""
    tokens: list[str] = []
    at, match_at, functions = 0, rules.tokens.match, rules.functions
    while (match := match_at(sql, at)) is not None:
        at, kind = match.end(), match.lastgroup
        if kind == "word":
            tokens.append(_word_token(match["word"], functions, sql.startswith("(", at)))
        elif kind == "end":
            return tokens, True
        elif (fixed := _FIXED_TOKENS.get(kind)) is not None:
            tokens.append(fixed)
        else:
            tokens.append(match["symbol"])
    return tokens, False


def _opens_group(tokens: list[str], at: int, rules: _Rules) -> bool:
    """Whether the ``(`` at ``at`` opens a group or a function that only reads. ``tokens`` begins with three ``""``."""
    before, behind = tokens[at - 1], tokens[at - 2]
    if behind == ".":  # whatever the word is, behind a schema it names a function: the database's own, or another
        return before.endswith("(") and tokens[at - 3] == rules.schema and tokens[at - 4 : at - 3] != ["."]
    if before.endswith("(") or before in _OPENS_GROUP or before in _OPERATORS or before in {"", ","}:
        return True
    if before == "join" and tokens[at + 1 : at + 2] == ["select"]:  # no argument of a call begins with SELECT
        return True
    if behind == "with" or tokens[at - 3 : at - 1] == ["with", "recursive"]:  # the columns of a named query
        return True
    return before not in rules.not_groups and behind in _OPENS_GROUP_BEHIND.get(before, ())


def _expects_type(before: str, opened: list[str]) -> bool:
    return before == "::" or (before == "as" and bool(opened) and opened[-1] == "cast(")


def _read_token_allowed(part: str, before: str) -> bool:
    """Whether a non-parenthesis token ``part`` after ``before`` is allowed in a read statement."""
    if part == "?":
        return before in _BEFORE_VALUE  # elsewhere the word before it can be a type of the application
    if part == ".":
        return before == '"' or before.isidentifier()
    if part in _READ_PUNCTUATION:
        return True
    return part not in _NEVER_IN_A_READ and (part[0].isalpha() or part[0] == "_")


def _only_reads(tokens: list[str], rules: _Rules) -> bool:
    """Whether every token is one that a read can have where it stands; anything not listed is no proof."""
    opened: list[str] = []
    tokens = ["", "", "", *tokens]
    for at in range(3, len(tokens)):
        part, before = tokens[at], tokens[at - 1]
        if _expects_type(before, opened):
            allowed = part in rules.types
        elif part == "(":
            allowed = _opens_group(tokens, at, rules)
            opened.append(before)
        elif part == ")":
            if not opened:
                return False
            opened.pop()
            allowed = True
        else:
            allowed = _read_token_allowed(part, before)
        if not allowed:
            return False
    return not opened


def _starts_write(tokens: list[str], at: int) -> bool:
    while at < len(tokens) and tokens[at] == "(":
        at += 1
    return at + 1 < len(tokens) and tokens[at] in _CTE_WRITE and tokens[at + 1] not in _NOT_WRITE_TARGET


def _groups(tokens: list[str], at: int) -> Iterator[tuple[int, int]]:
    """Where each outermost group from ``at`` on opens and closes. One that never closes ends behind the last token."""
    depth = start = 0
    for i in range(at, len(tokens)):
        if tokens[i] == "(":
            depth += 1
            start = i if depth == 1 else start
        elif tokens[i] == ")":
            depth -= 1
            if depth == 0:
                yield start, i
    if depth > 0:
        yield start, len(tokens)


def _with_writes(tokens: list[str]) -> bool:
    """Whether a ``WITH`` statement runs a write in a CTE body or as its main statement."""
    base = next((i for i, part in enumerate(tokens) if part != "("), len(tokens))
    for start, end in _groups(tokens, base):
        if tokens[start - 1] not in {"as", "materialized"}:
            continue
        if _starts_write(tokens, start + 1) or _starts_write(tokens, end + 1):
            return True
        if tokens[end + 1 : end + 2] != [","]:
            return False
    return False


def statement_effect(sql: str, dialect: Dialect) -> Effect:
    """What ``sql`` does, as far as its text proves it. A statement over the scan limit is not read at all."""
    rules = _RULES.get(dialect)
    if rules is None or len(sql) > MAX_SCAN_LENGTH:
        return "unknown"
    tokens, whole = _tokenize(sql, rules)
    head = next((part for part in tokens if part != "("), "")
    if head in _WRITE_FIRST:
        return "write"
    if not whole or head not in _READ_FIRST:
        return "unknown"
    if tokens[-1] == ";":
        tokens.pop()
    if _only_reads(tokens, rules):
        return "read"
    wrote = ";" not in tokens and ("into" in tokens or (head == "with" and _with_writes(tokens)))
    return "write" if wrote else "unknown"


def remembered_effect(maxsize: int) -> Callable[[str, Dialect], Effect]:
    """``statement_effect`` with its last answers. A statement with its numbers in the text is a new one each time, but
    no rule above tells one run of digits from another, so they share one answer. The text itself, which can hold a
    secret, is not kept: the key is its digest."""
    judged: dict[tuple[bytes, Dialect], Effect] = {}

    def effect(sql: str, dialect: Dialect) -> Effect:
        if len(sql) > MAX_SCAN_LENGTH:
            return "unknown"
        text = _DIGITS.sub("0", sql)
        key = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest(), dialect
        answer = judged.get(key)
        if answer is None:
            answer = statement_effect(text, dialect)
            if len(judged) >= maxsize:
                judged.clear()  # one call, so another thread never meets a dict that changes while it is walked
            judged[key] = answer
        return answer

    return effect
