"""URL credential masking for paths and percent-encoded URLs.

Paths are split on ``/`` before per-segment secret checks, which breaks URLs embedded in a path
(``/postgresql://user:pw@host/db``, ``/jdbc:oracle:thin:user/pw@host:1521/db``) and their percent-encoded forms
(``%2F``, ``%3A``, ``%40``). Ordinary paths without ``://``, ``jdbc:`` or their encoded forms stay unchanged.
"""

from __future__ import annotations

import re

from sharpit.engine.sqltext import MASK

PATH_URL_HINT = re.compile(r"(?::|%3a)(?:/|%2f)|jdbc(?::|%3a)", re.IGNORECASE | re.ASCII)
_PATH_URL_AUTH = re.compile(r"://((?:(?!['\"](?:[,:}]|\](?!/)))[^/?#\s])++)", re.ASCII)
# a proxy may merge ``//`` into ``/``: then ``http`` or a user name with a password marks a URL
_MERGED_URL_AUTH = re.compile(
    r"(?:https?:/(?!/)|[a-z0-9+.-]{2}:/(?!/)(?=[^/?#\s:@]*:))([^/?#\s]++)", re.IGNORECASE | re.ASCII
)
_ENCODED_URL_AUTH = re.compile(
    r"(?:%3a(?:/|%2f){2}|:(?:/%2f|%2f(?:/|%2f)))([^/?#\s'\"]++)",
    re.IGNORECASE | re.ASCII,
)
_URL_DELIMITERS = {"3a": ":", "2f": "/", "40": "@", "2b": "+", "3f": "?", "23": "#", "26": "&", "3d": "="}
_PCT_DELIMITER = re.compile(r"%(?:3[adf]|2[fb63]|40)", re.IGNORECASE | re.ASCII)


def _decode_url_delimiters(text: str) -> tuple[str, list[int]]:
    parts: list[str] = []
    starts: list[int] = []
    cursor = 0
    for found in _PCT_DELIMITER.finditer(text):
        pos = found.start()
        parts.extend((text[cursor:pos], _URL_DELIMITERS[found[0][1:].lower()]))
        starts.extend((*range(cursor, pos), pos))
        cursor = found.end()
    parts.append(text[cursor:])
    starts.extend(range(cursor, len(text) + 1))
    return "".join(parts), starts


def _url_authority_spans(text: str, authority: re.Pattern[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for found in authority.finditer(text):
        run = found[1]
        at = max(run.rfind("@"), run.rfind("%40"))
        if at > 0 and run[:at] != MASK:
            spans.append((found.start(1), found.start(1) + at))
    return spans


def _oracle_login_spans(text: str, oracle_login: re.Pattern[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for found in oracle_login.finditer(text):
        run = found[2]
        at = max(run.rfind("@"), run.rfind("%40"))
        if at < 0 and MASK in run:
            at = run.rfind(MASK) + len(MASK)
        if at > 0 and run[:at] != MASK:
            spans.append((found.start(2), found.start(2) + at))
    return spans


def _credential_spans(text: str, oracle_login: re.Pattern[str]) -> list[tuple[int, int]]:
    spans = _url_authority_spans(text, _PATH_URL_AUTH) if "://" in text else []
    if ":/" in text:
        spans += _url_authority_spans(text, _MERGED_URL_AUTH)
    if ("@" in text or "%40" in text or MASK in text) and "oracle" in text.lower():
        spans.extend(_oracle_login_spans(text, oracle_login))
    return spans


def _encoded_authority_spans(text: str) -> list[tuple[int, int]]:
    """Hide encoded-``://`` authority credentials up to the last ``@`` or ``%40`` before a literal delimiter.

    When ``://`` is percent-encoded, an encoded ``/``, ``?`` or ``#`` inside a password cannot be distinguished from a
    path, query or fragment separator after decoding. The authority therefore runs to the last ``@`` or ``%40`` before
    a literal ``/``, ``?``, ``#``, quote or whitespace, and is hidden up to that ``@`` when it holds a ``:`` (literal
    or encoded) before it. Without such a ``:``, decoding keeps the existing behaviour.
    """
    if "@" not in text and "%40" not in text:
        return []
    spans: list[tuple[int, int]] = []
    for found in _ENCODED_URL_AUTH.finditer(text):
        run = found[1]
        at = max(run.rfind("@"), run.rfind("%40"))
        if at > 0:
            head = run[:at]
            if ":" in head or "%3a" in head.lower():
                spans.append((found.start(1), found.start(1) + at))
    return spans


def _merge_edits(text: str, raw: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(raw):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [(start, end, MASK) for start, end in merged if text[start:end] != MASK]


def url_credential_edits(
    text: str, oracle_login: re.Pattern[str], *, decoded: bool = False
) -> list[tuple[int, int, str]]:
    """Return ascending, disjoint ``(start, end, MASK)`` edits for URL credentials in ``text``."""
    if decoded:
        if "%" not in text or _PCT_DELIMITER.search(text) is None:
            return []
        view, starts = _decode_url_delimiters(text)
        raw = [(starts[start], starts[end]) for start, end in _credential_spans(view, oracle_login)]
        raw += _encoded_authority_spans(text)
    else:
        raw = _credential_spans(text, oracle_login)
    return _merge_edits(text, raw) if raw else []


def _apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    if not edits:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end, replacement in edits:
        parts += (text[cursor:start], replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def mask_path_urls(path: str, oracle_login: re.Pattern[str]) -> str:
    """Hide URL credentials in ``path`` (raw and percent-encoded); paths without ``://`` or ``jdbc:`` stay intact."""
    if (":" not in path and "%" not in path) or PATH_URL_HINT.search(path) is None:
        return path
    shown = _apply(path, url_credential_edits(path, oracle_login))
    if "%" in shown:
        shown = _apply(shown, url_credential_edits(shown, oracle_login, decoded=True))
    return shown
