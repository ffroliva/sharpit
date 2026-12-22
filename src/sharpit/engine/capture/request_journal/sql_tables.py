"""SQL table-name and DML write-target extraction (BootUI ``SqlTables.java``)."""

from __future__ import annotations

import re

MAX_TABLES = 16

_IDENTIFIER = (
    r"(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])"
    r"(?:\s*\.\s*(?:[\w$]+|\"[^\"]+\"|`[^`]+`|\[[^\]]+\]))*"
)
_IDENTIFIERS_RE = re.compile(_IDENTIFIER)
_DELETE_IDENTIFIER = rf"{_IDENTIFIER}(?:\s*\.\s*\*)?"
_TABLE_RE = re.compile(rf"\b(?:from|join|into|update)\s+({_IDENTIFIER})", re.IGNORECASE)
_WRITE_TARGET_RE = re.compile(
    rf"^\s*(insert\s+into|update|delete\s+from|merge\s+into)\s+({_IDENTIFIER})",
    re.IGNORECASE,
)
_UPDATE_SET_RE = re.compile(rf"^\s+(?:(?:as\s+)?{_IDENTIFIER}\s+)?set\b", re.IGNORECASE)
_FROM_RE = re.compile(r"\bfrom\b", re.IGNORECASE)
_USING_RE = re.compile(r"\busing\b", re.IGNORECASE)
_DML_HEAD_RE = re.compile(r"^\s*(?:insert|update|delete|merge|replace)\b", re.IGNORECASE)
_DIALECT_TARGET_RE = re.compile(
    r"^\s*(?:insert|update|delete|merge|replace)\s+"
    r"(?:(?:into|from|ignore|low_priority|high_priority|delayed|quick|only)\s+"
    rf"|top\s*\([^)]*\)\s+)*({_IDENTIFIER})",
    re.IGNORECASE,
)
_TABLE_LIST_RE = re.compile(
    rf"\b(?:from|into|update|using)\s+({_DELETE_IDENTIFIER}(?:\s*,\s*{_DELETE_IDENTIFIER})*)",
    re.IGNORECASE,
)
_DELETE_LIST_RE = re.compile(
    rf"^\s*delete\s+({_DELETE_IDENTIFIER}(?:\s*,\s*{_DELETE_IDENTIFIER})*)\s+from\b",
    re.IGNORECASE,
)
_TARGET_MODIFIERS = frozenset({"ignore", "low_priority", "high_priority", "delayed", "quick", "top", "all", "first"})
_NOT_TABLES = frozenset({"select", "lateral", "unnest", "values", "only", "dual"})
_UNQUOTE_RE = re.compile(r'["`\[\]\s]')
_TABLE_KEYWORDS = frozenset({"from", "join", "into", "update"})


def _table_name(identifier: str) -> str:
    return _UNQUOTE_RE.sub("", identifier).lower()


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


def _skip_comment(sql: str, index: int) -> tuple[int, bool] | None:
    if sql.startswith("--", index):
        nl = sql.find("\n", index + 2)
        return (len(sql) if nl < 0 else nl), False
    if sql.startswith("/*", index):
        end = sql.find("*/", index + 2)
        stop = len(sql) if end < 0 else end + 2
        nested = sql.find("/*", index + 2, stop)
        uncertain = nested >= 0 or sql.startswith(("/*!", "/*M!", "/*m!"), index)
        return stop, uncertain
    return None


def _read_word(sql: str, index: int) -> tuple[str, int]:
    end = index + 1
    length = len(sql)
    while end < length and (ord(sql[end]) >= 128 or sql[end].isalnum() or sql[end] in "_$"):
        end += 1
    return sql[index:end], end


def _is_word_start(ch: str) -> bool:
    return ord(ch) >= 128 or ch.isalnum() or ch in "_$"


def _quoted_or_dollar_end(sql: str, index: int, ch: str) -> int | None:
    if ch == "'":
        return _skip_quoted(sql, index, "'")
    if ch == "$":
        end = _dollar_quote_end(sql, index)
        return end if end >= 0 else None
    return None


def _emit_double_quoted(
    sql: str, index: int, out: list[str], expected: bool, continues: bool
) -> tuple[int, bool, bool]:
    end = _skip_quoted(sql, index, '"')
    prev = next((c for c in reversed(out) if not c.isspace()), "")
    keep = expected or (continues and prev == ".")
    out.append(sql[index:end] if keep else "?")
    return end, False, keep


def _expects_table_after(word: str, *, target_lists: bool, expected: bool) -> bool:
    lower = word.lower()
    if lower in _TABLE_KEYWORDS:
        return True
    if not target_lists:
        return False
    return lower in {"delete", "using"} or (expected and (lower in _TARGET_MODIFIERS or lower == "only"))


def _emit_token(
    sql: str,
    index: int,
    out: list[str],
    expected: bool,
    continues: bool,
    *,
    target_lists: bool,
) -> tuple[int, bool, bool]:
    ch = sql[index]
    if (literal_end := _quoted_or_dollar_end(sql, index, ch)) is not None:
        out.append("?")
        return literal_end, False, False
    if ch == '"':
        return _emit_double_quoted(sql, index, out, expected, continues)
    if ch in ("`", "["):
        end = _skip_quoted(sql, index, "]" if ch == "[" else ch)
        out.append(sql[index:end])
        return end, False, True
    if _is_word_start(ch):
        word, end = _read_word(sql, index)
        out.append(word)
        is_kw = _expects_table_after(word, target_lists=target_lists, expected=expected)
        return end, is_kw, expected and not is_kw
    out.append(ch)
    if target_lists and ch == "," and continues:
        return index + 1, True, False
    if not ch.isspace() and ch != ".":
        expected = continues = False
    return index + 1, expected, continues


def _sanitize(sql: str, *, target_lists: bool) -> tuple[str, bool]:
    out: list[str] = []
    uncertain = "…" in sql
    index = 0
    length = len(sql)
    expected = False
    continues = False
    while index < length:
        if (comment := _skip_comment(sql, index)) is not None:
            index, comment_uncertain = comment
            uncertain = uncertain or comment_uncertain
            if out and out[-1] != " ":
                out.append(" ")
            continue
        index, expected, continues = _emit_token(sql, index, out, expected, continues, target_lists=target_lists)
    text = "".join(out)
    return text, uncertain or ("#" in text)


def sql_tables(sql: str | None) -> list[str]:
    """Extract distinct referenced table names from ``sql``, bounded by ``MAX_TABLES``."""
    if not sql or not sql.strip():
        return []
    tables: list[str] = []
    seen: set[str] = set()
    text, _ = _sanitize(sql, target_lists=False)
    for match in _TABLE_RE.finditer(text):
        if len(tables) >= MAX_TABLES:
            break
        table = _table_name(match.group(1))
        if table and table not in _NOT_TABLES and table not in seen:
            seen.add(table)
            tables.append(table)
    return tables


def _is_alias_resolved_target(raw_target: str, rest: str) -> bool:
    from_match = _FROM_RE.search(rest)
    if from_match is None:
        return False
    if raw_target.startswith('"'):
        return True
    alias_re = re.compile(rf'[\w$"`\]\)]\s+(?:as\s+)?{re.escape(raw_target)}(?=\s|[,;)]|$)', re.IGNORECASE)
    return alias_re.search(rest[from_match.end() :]) is not None


def write_target(sql: str | None) -> str | None:
    """Single target named at an INSERT INTO, UPDATE, DELETE FROM, or MERGE INTO head, else ``None``."""
    if not sql or not sql.strip():
        return None
    text, uncertain = _sanitize(sql, target_lists=True)
    if uncertain:
        return None
    match = _WRITE_TARGET_RE.match(text)
    if match is None:
        return None
    raw_target = match.group(2)
    target = _table_name(raw_target)
    if target in _NOT_TABLES or target in _TARGET_MODIFIERS:
        return None
    head = match.group(1).lower()
    is_update = head == "update"
    is_delete = head.startswith("delete")
    rest = text[match.end() :]
    if is_delete and (rest.lstrip().startswith((",", ".*")) or _USING_RE.search(rest) is not None):
        return None
    if is_update and _UPDATE_SET_RE.match(rest) is None:
        return None
    if (is_update or is_delete) and "." not in target and _is_alias_resolved_target(raw_target, rest):
        return None
    return target


def _add_candidate_lists(candidates: set[str], pattern: re.Pattern[str], statement: str) -> None:
    for match in pattern.finditer(statement):
        for name_match in _IDENTIFIERS_RE.finditer(match.group(1)):
            if len(candidates) >= MAX_TABLES:
                return
            name = _table_name(name_match.group())
            if name and name not in _NOT_TABLES and name not in _TARGET_MODIFIERS:
                candidates.add(name)


def _statement_has_write(statement: str, *, uncertain: bool) -> bool:
    if _DML_HEAD_RE.match(statement) is None:
        return False
    if not uncertain and write_target(statement) is not None:
        return True
    candidates = set(sql_tables(statement)) - _TARGET_MODIFIERS
    for pattern in (_DIALECT_TARGET_RE, _TABLE_LIST_RE, _DELETE_LIST_RE):
        _add_candidate_lists(candidates, pattern, statement)
    candidates.discard("set")
    return bool(candidates)


def _split_statements(text: str) -> list[str]:
    statements: list[str] = []
    start = 0
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in ('"', "`", "["):
            index = _skip_quoted(text, index, "]" if ch == "[" else ch)
            continue
        if ch == ";":
            statements.append(text[start:index])
            start = index + 1
        index += 1
    statements.append(text[start:])
    return statements


def has_write_targets(sql: str | None) -> bool:
    """Whether ``sql`` contains a DML statement with exact or candidate write targets."""
    if not sql or not sql.strip():
        return False
    previews: list[str] = []
    uncertain = False
    for preview in re.split(r"(?<=…);\n", sql):
        text, preview_uncertain = _sanitize(preview, target_lists=True)
        previews.append(text)
        uncertain = uncertain or preview_uncertain
    return any(_statement_has_write(stmt, uncertain=uncertain) for text in previews for stmt in _split_statements(text))
