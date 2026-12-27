"""Statement text of the ``oracle`` panel: every literal and password hidden, or no text at all.

Port of BootUI ``OracleQueryText``. ``V$SQLSTATS.SQL_TEXT`` keeps the literals of a statement, so they are hidden under
every exposure, ``FULL`` included. The text is read once from left to right, before anything is replaced in it: a rule
that edits the raw text can take a quote with it, and then a later literal reads as code.
"""

from __future__ import annotations

import re

from sharpit.engine.masking import Exposure, Masker

_MAX_READ = 1000  # what SQL_TEXT holds
_MAX_SHOWN = 400
_WORD = r"A-Za-z0-9_$#\x80-\U0010ffff"
_TOKEN = re.compile(
    rf"""(?P<space>[\x00-\x20\x7f]+)
    |(?P<line>--[^\n]*)
    |(?P<comment>/\*)
    |(?P<alternative>[nN]?[qQ]')
    |(?P<string>[nN]?')
    |(?P<quoted>")
    |(?P<bind>:[0-9]+(?![{_WORD}.]))
    |(?P<number>\.?[0-9](?:[eE][+-][0-9]|[{_WORD}.])*)
    |(?P<boolean>(?<!\.)(?:true|false)(?![{_WORD}]))
    |(?P<word>[{_WORD}]+)""",
    re.VERBOSE | re.IGNORECASE,
)
_STRING_REST = re.compile(r"(?:[^']++|'')*+'")
_QUOTED_REST = re.compile(r'(?:[^"]++|"")*+"')
_CLOSING = {"[": "]", "{": "}", "<": ">", "(": ")"}
_NO_DELIMITER = tuple(" \t\r\n")
_NAME = re.compile(r"[A-Za-z0-9_$#]{1,128}")

# The rules below read the text without its literals, comments and non-ASCII names, each space run one space.
_CONNECTION = re.compile(r"://|jdbc:", re.IGNORECASE)  # in no statement outside a literal
# What follows holds one password or several, quoted or not: ``REPLACE old``, a second user, a second link
_PASSWORDS = re.compile(
    r"\b(identified by|administer key management|(?:en|de)crypt using(?! ?\?))(?![\w$#]).*", re.IGNORECASE
)
_QUOTED_AFTER_BY = re.compile(r'\b(by) ?"[^"]*"', re.IGNORECASE)
_KEYED_NUMBER = re.compile(r'([\w$#")?]|[?"] ):[0-9]+')  # the value of a JSON member, no bind variable
_IN_LIST = re.compile(r"\b(in) ?\( ?\?(?: ?, ?\?)+ ?\)", re.IGNORECASE)


def _end(raw: str, token: re.Match[str]) -> int:
    """The index after ``token``, its closing quote or mark included; -1 when that is missing."""
    start, kind = token.end(), token.lastgroup
    if kind in ("comment", "alternative"):
        opened = raw[start : start + 1]
        closing = "*/" if kind == "comment" else f"{_CLOSING.get(opened, opened)}'"
        found = raw.find(closing, start if kind == "comment" else start + 1)
        return found + 2 if found >= 0 else -1
    if kind in ("string", "quoted"):
        rest = (_STRING_REST if kind == "string" else _QUOTED_REST).match(raw, start)
        return rest.end() if rest else -1
    return start


def _shown_word(word: str) -> str | None:
    """A name in ASCII, ``?`` for another one. None for a sign that Oracle may read as a space or a quote."""
    if word.isascii():
        return word if _NAME.fullmatch(word) else "?"
    return "?" if all(c.isalnum() or c in "_$#" for c in word) else None


def _is_unclear(raw: str, token: re.Match[str]) -> bool:
    """Whether it is not known where the server ends ``token``."""
    kind, end = token.lastgroup, token.end()
    if kind == "line":  # a carriage return alone may end the comment or not
        return "\r" in token[0][:-1]
    if kind == "alternative":  # a blank is no delimiter
        return raw.startswith(_NO_DELIMITER, end)
    return kind == "number" and token[0][-1] in "qQ" and raw.startswith("'", end)  # ``1q'``: a literal of which kind?


def _shown(raw: str, token: re.Match[str], end: int) -> str | None:
    """What stands for ``token`` in the text; None when it is not known how the server reads it."""
    kind = token.lastgroup
    if _is_unclear(raw, token):
        return None
    if kind in ("space", "line", "comment"):
        return " "
    if kind == "bind":
        return token[0]
    if kind == "word":
        return _shown_word(token[0])
    if kind == "quoted" and _NAME.fullmatch(raw, token.end(), end - 1):
        return raw[token.start() : end]
    return "?"


def _scrub(raw: str, cut: bool) -> str | None:
    """``raw`` without literals, comments and passwords; None when the end of one is missing and nothing cut it."""
    out: list[str] = []
    at = 0
    while at < len(raw):
        token = _TOKEN.match(raw, at)
        if token is None:  # an operator or a bracket
            out.append(raw[at])
            at += 1
            continue
        end = _end(raw, token)
        shown = _shown(raw, token, end)
        if shown is None or (end < 0 and not cut):
            return None
        out.append(shown)
        if end < 0:
            break
        at = end
    text = re.sub(" +", " ", "".join(out)).strip()
    if _CONNECTION.search(text):
        return None
    text = _QUOTED_AFTER_BY.sub(r"\1 ?", _PASSWORDS.sub(r"\1 ?", text))
    return _IN_LIST.sub(r"\1 (?)", _KEYED_NUMBER.sub(r"\1:?", text))


def oracle_query_text(masker: Masker, raw: str | None, exposure: Exposure, cut: bool) -> str | None:
    """``raw`` as the panel shows it, or None. ``cut`` says that the server may have cut it, inside a literal too."""
    if raw is None or exposure is Exposure.METADATA_ONLY or masker.holds_never_shown(raw):
        return None
    text = masker.mask_statement(_scrub(raw[:_MAX_READ], cut or len(raw) > _MAX_READ) or "")
    if not text:
        return None
    return text if len(text) <= _MAX_SHOWN else f"{text[: _MAX_SHOWN - 1]}…"
