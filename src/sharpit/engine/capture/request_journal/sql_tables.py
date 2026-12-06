"""SQL table-name extraction for request journal touched-resource summaries."""

from __future__ import annotations

import re

MAX_TABLES = 16

_IDENTIFIER = (
    r"(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])"
    r"(?:\s*\.\s*(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\]))*"
)
_TABLE_RE = re.compile(rf"\b(?:from|join|into|update)\s+({_IDENTIFIER})", re.IGNORECASE)
_NOT_TABLES = frozenset({"select", "lateral", "unnest", "values", "only", "dual"})
_UNQUOTE_RE = re.compile(r'["`\[\]\s]')


def _skip_quoted(sql: str, index: int, closing: str) -> int:
    cursor = index + 1
    length = len(sql)
    while cursor < length:
        ch = sql[cursor]
        if ch == "\\" and closing == "'" and cursor + 1 < length:
            cursor += 2
            continue
        if ch == closing:
            if cursor + 1 < length and sql[cursor + 1] == closing:
                cursor += 2
                continue
            return cursor + 1
        cursor += 1
    return length


def _dollar_quote_end(sql: str, index: int) -> int:
    if index > 0 and (sql[index - 1].isalnum() or sql[index - 1] in "_$"):
        return -1
    cursor = index + 1
    length = len(sql)
    while cursor < length:
        ch = sql[cursor]
        if ch == "$":
            tag = sql[index : cursor + 1]
            end = sql.find(tag, cursor + 1)
            return length if end < 0 else end + len(tag)
        if not (ch.isalpha() or ch == "_" or (cursor > index + 1 and ch.isdigit())):
            return -1
        cursor += 1
    return -1


def _skip_comment(sql: str, index: int) -> int | None:
    if sql.startswith("--", index):
        nl = sql.find("\n", index + 2)
        return len(sql) if nl < 0 else nl
    if sql.startswith("/*", index):
        end = sql.find("*/", index + 2)
        return len(sql) if end < 0 else end + 2
    return None


def _read_word(sql: str, index: int) -> tuple[str, int]:
    end = index + 1
    length = len(sql)
    while end < length and (ord(sql[end]) >= 128 or sql[end].isalnum() or sql[end] in "_$"):
        end += 1
    return sql[index:end], end


def _strip_literals_and_comments(sql: str) -> str:
    out: list[str] = []
    index = 0
    length = len(sql)
    expected = False
    continues = False
    while index < length:
        if (skip := _skip_comment(sql, index)) is not None:
            index = skip
            if out and out[-1] != " ":
                out.append(" ")
            continue
        ch = sql[index]
        dollar_end = _dollar_quote_end(sql, index) if ch == "$" else -1
        if ch == "'" or dollar_end >= 0:
            index = _skip_quoted(sql, index, "'") if ch == "'" else dollar_end
            out.append("?")
            expected = continues = False
        elif ch == '"':
            end = _skip_quoted(sql, index, '"')
            prev = next((c for c in reversed(out) if not c.isspace()), "")
            keep = expected or (continues and prev == ".")
            out.append(sql[index:end] if keep else "?")
            index = end
            expected, continues = False, keep
        elif ch in ("`", "["):
            end = _skip_quoted(sql, index, "]" if ch == "[" else ch)
            out.append(sql[index:end])
            index = end
            expected, continues = False, True
        elif ord(ch) >= 128 or ch.isalnum() or ch in "_$":
            word, index = _read_word(sql, index)
            out.append(word)
            is_kw = word.lower() in {"from", "join", "into", "update"}
            expected, continues = is_kw, (expected and not is_kw)
        else:
            out.append(ch)
            if not ch.isspace() and ch != ".":
                expected = continues = False
            index += 1
    return "".join(out)


def sql_tables(sql: str | None) -> list[str]:
    """Extract distinct referenced table names from ``sql``, bounded by ``MAX_TABLES``."""
    if not sql or not sql.strip():
        return []
    tables: list[str] = []
    seen: set[str] = set()
    for match in _TABLE_RE.finditer(_strip_literals_and_comments(sql)):
        if len(tables) >= MAX_TABLES:
            break
        table = _UNQUOTE_RE.sub("", match.group(1)).lower()
        if table and table not in _NOT_TABLES and table not in seen:
            seen.add(table)
            tables.append(table)
    return tables
