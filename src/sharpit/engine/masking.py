"""Secret masking.

Port of BootUI's ``KeywordPatternMasker``, ``SecretValueDetector``, ``ValueExposure`` and ``SecretMasker``.
Regexes are kept verbatim (sharpit widenings are marked); they use ``re.ASCII`` because Java's ``\\s``/``\\b`` are
ASCII-only by default.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Protocol
from urllib.parse import unquote, unquote_plus

from sharpit.engine.path_urls import PATH_URL_HINT, mask_path_urls, url_credential_edits
from sharpit.engine.sqltext import MASK


class Exposure(StrEnum):
    MASKED = "MASKED"
    METADATA_ONLY = "METADATA_ONLY"
    FULL = "FULL"


# ---- SecretValueDetector -------------------------------------------------------------------------------------------
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+")  # used with fullmatch
_PEM_LABEL = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
_PEM_MARKER = "PRIVATE KEY"
_AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.ASCII)
# sharpit widening: the user part may be empty (redis://:pw@host), so `*` where BootUI has `+`
_URL_USERINFO = re.compile(r"://[^/?#\s:@]*:[^/?#\s@]+@", re.ASCII)
# sharpit widening: userinfo with no password is a key too (Sentry DSN https://<key>@host/1); fail closed
_URL_USER_ONLY = re.compile(r"://[^/?#\s@]+@", re.ASCII)
# sharpit widening: ADO.NET / ODBC / Azure connection-string credential segments
_CONNECTION_STRING_CREDENTIAL = re.compile(
    r"(?:^|;)\s*(?:password|pwd|accountkey|sharedaccesskey)\s*=", re.IGNORECASE | re.ASCII
)
_URL_QUERY_CREDENTIAL = re.compile(
    r"[?&](?:access[-_]?token|refresh[-_]?token|id[-_]?token|auth[-_]?token|session[-_]?token|client[-_]?secret"
    r"|secret[-_]?key|api[-_]?key|access[-_]?key|password|passwd|passphrase|pwd|secret|token|credential)=[^&\s]+",
    re.IGNORECASE | re.ASCII,
)
# sharpit widening (0.3.0 spec §14): vendor token prefixes for positional values
_VENDOR_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk_live_|sk_test_|rk_live_|pk_live_|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|xoxb-|xoxp-|xoxa-|AIza|sk-ant-|sk-proj-)[A-Za-z0-9_-]{16,}"
)


_VENDOR_PREFIXES = (
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "pk_live_",
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "github_pat_",
    "glpat-",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "AIza",
    "sk-ant-",
    "sk-proj-",
)  # fmt: skip: keep in step with _VENDOR_TOKEN
_VENDOR_PREFIX = re.compile("|".join(map(re.escape, _VENDOR_PREFIXES)))
_SECRET_HINTS = ("=", "://", "eyJ", _PEM_MARKER, "AKIA", "ASIA", *_VENDOR_PREFIXES)
_SECRET_HINT = re.compile("|".join(re.escape(hint) for hint in _SECRET_HINTS))
# the hints one word can hold: a hint with a space in it spans two words, and the token pass reads one word at a time
_WORD_HINT = re.compile("|".join(re.escape(hint) for hint in _SECRET_HINTS if not re.search(r"\s", hint)))
_HINTED_WORDS_MAX = 16  # past this many words with a hint, the pass over every word costs less than one per hint


def _has_vendor_token(value: str) -> bool:
    return _VENDOR_PREFIX.search(value) is not None and _VENDOR_TOKEN.search(value) is not None


def _has_pem_private_key(value: str) -> bool:
    """``BEGIN[A-Z0-9 ]*PRIVATE KEY``, by finds: each search starts past the last match, so it stays linear."""
    start = 0
    while (key := value.find(_PEM_MARKER, start)) >= 0:
        begin = value.rfind("BEGIN", start, key)
        if begin >= 0 and not value[begin + len("BEGIN") : key].strip(_PEM_LABEL):
            return True
        start = key + len(_PEM_MARKER)
    return False


# An Oracle login has no ``//`` before it, or a ``/`` where a URL has ``:`` (BootUI's ``ORACLE_JDBC_CREDENTIALS``, in a
# linear-time form). A run that starts with ``@`` or ``/@`` (a wallet) holds no login. The run is taken whole, ``@`` or
# not, so no text is read twice. A quoted part may hold spaces; any other quote ends the run when it closes a string,
# as in compact JSON (``]/`` ends a proxy user). After ``://``, ``host/service?name=``, ``host:port/`` and ``[`` (IPv6)
# are an address
_ORACLE_LOGIN = re.compile(
    r"""(jdbc:(?:[a-z0-9_-]+:){0,4}oracle:[a-z0-9]+:"""
    r"""|oracle(?:\+[a-z0-9_]+)?://(?!\[|[^\s:/@?"]*/[^\s/?@"]*\?[\w.%-]+=)"""
    r"""(?=(?:"[^"]*"|[^\s:/@])*+(?:/|:(?!\d+/)[^\s/@]*/)))"""
    r"""(?!/?(?:@|%40))((?:(?<=[:/\[])\\?"[^"\r\n]*"|(?!["'](?:[,:}]|\](?!/)))\S)++)""",
    re.IGNORECASE | re.ASCII,
)


def _may_hold_oracle_login(text: str) -> bool:
    # no any(): this runs for every header, and a generator costs more than the three searches
    return ("@" in text or "%40" in text or MASK in text) and "oracle" in text.lower()


def _mask_oracle_login(m: re.Match[str]) -> str:
    """Hide up to the last ``@``, percent-encoded or not: a password may hold one, a host may not. With none left, an
    earlier pass may have hidden it: hide through the last mask."""
    at = max(m[2].rfind("@"), m[2].rfind("%40"))
    if at < 0 and MASK in m[2]:
        at = m[2].rfind(MASK) + len(MASK)
    return f"{m[1]}{MASK}{m[2][at:]}" if at > 0 else m[0]


def is_secret_value(value: str) -> bool:
    """True when the value matches a high-confidence secret pattern (SecretValueDetector) or holds an Oracle login."""
    return (
        _is_secret_word(value)
        or ("%" in value and _has_url_login(unquote(value)))
        or (_may_hold_oracle_login(value) and _ORACLE_LOGIN.sub(_mask_oracle_login, value) != value)
    )


def _has_url_login(value: str) -> bool:
    return "://" in value and bool(_URL_USERINFO.search(value) or _URL_USER_ONLY.search(value))


def _is_secret_word(value: str) -> bool:
    """``is_secret_value`` for the text passes, which leave an Oracle login to its own pass: it keeps the host."""
    if _SECRET_HINT.search(value) is None:  # fast path: every pattern below needs one of them
        return False
    return bool(
        _JWT.fullmatch(value.strip())
        or _has_pem_private_key(value)
        or _AWS_ACCESS_KEY.search(value)
        or _has_url_login(value)
        or _CONNECTION_STRING_CREDENTIAL.search(value)
        or _URL_QUERY_CREDENTIAL.search(value)
        or _has_vendor_token(value)
    )


# ---- KeywordPatternMasker -----------------------------------------------------------------------------------------
DEFAULT_KEY_PATTERNS = (
    "password", "passwd", "passphrase", "pwd", "secret", "token", "key", "credential", "credentials", "private",
    "apikey", "api-key", "client-secret", "client_secret", "auth", "authorization", "session-id", "session_id",
    "pgpass",  # sharpit widening: libpq PGPASS / PGPASSFILE
)  # fmt: skip
# sharpit widening: ``pass`` and ``pw`` as a whole name segment (DB_PASS, user_pw), never inside a word (bypass, PWM)
_PASS_SEGMENT = re.compile(r"(?:^|[_.-])(?:pass|pw)(?:$|[_.-])")


# the two of BootUI's own header names (``SensitiveNames``) that no key pattern covers. The value is an identifier: it
# holds no space. A bare ``assessment_id`` is an ordinary name
_ASSESSMENT_NAME = re.compile(r"bootui[-_](?:assessment[-_]id|pentest[-_]self)", re.IGNORECASE | re.ASCII)
_ASSESSMENT_PAIR = re.compile(
    rf"""({_ASSESSMENT_NAME.pattern}\\?["']?\s*+[=:]\s*+\\?["']?)[^\s,;&'"\\]++""", re.IGNORECASE | re.ASCII
)
# sharpit widening: the user name for Nexus IQ may be the user code of a user token, which is half of a credential. This
# one setting only, in every spelling; other user names are shown. It may hold a space, so in text its line is hidden
_NEXUS_IQ_USER_NAME = re.compile(
    r"(?:(?:sharpit|bootui)[-_.]?)?vulnerabilities[-_.]?nexus[-_.]?iq[-_.]?username", re.IGNORECASE | re.ASCII
)
_NEXUS_IQ_USER_PAIR = re.compile(
    rf"""(?<![\w.-])({_NEXUS_IQ_USER_NAME.pattern}\\?["']?\s*+[=:]\s*+)[^\r\n]++""", re.IGNORECASE | re.ASCII
)


@functools.lru_cache(maxsize=1024)  # names repeat (headers, config keys) and are never secret themselves
def is_sensitive_key(name: str) -> bool:
    """Whether a value is hidden for its name: a header, a parameter, a setting or a span attribute."""
    return (
        _is_pair_key(name)
        or _ASSESSMENT_NAME.search(name) is not None
        or _NEXUS_IQ_USER_NAME.fullmatch(name) is not None
    )


@functools.lru_cache(maxsize=1024)
def _is_pair_key(name: str) -> bool:
    """Case-insensitive substring match on the default key patterns (KeywordPatternMasker.isSecret).

    What the pair rules of the text passes read. The assessment names are not among them: a pair rule that hid the
    scheme in ``<name>: Bearer <credential>`` would show the credential.
    """
    if not name.strip():
        return False
    lowered = name.lower()
    return any(p in lowered for p in DEFAULT_KEY_PATTERNS) or bool(_PASS_SEGMENT.search(lowered))


def _may_hold_sensitive_key(text: str) -> bool:
    """False only when no name in ``text`` can be a sensitive key: each one needs one of these substrings."""
    lowered = text.lower()
    return any(p in lowered for p in DEFAULT_KEY_PATTERNS) or any(p in lowered for p in ("pass", "pw", "cookie"))


# ---- text masking (0.2.0, spec §11) --------------------------------------------------------------------------------
# userinfo (user:password@ or a bare key@) is replaced whole, before the token pass can swallow the URL
_TEXT_USERINFO = re.compile(r"""://[^/?#\s@]+@(?:[^/?#\s@"',;<>(){}\[\]]*+@)*+""", re.ASCII)
# "key": value (JSON), 'key': value (a Python dict repr), key=value and key: value. Only the key is matched: where a
# value ends is a guess (quotes, brackets, spaces in a password), so a sensitive value is masked to the end of its line
_TEXT_QUOTED_PAIR = re.compile(r"""(["'])([^"'\\\n]*)\1\s*:\s*""")
_TEXT_PAIR = re.compile(r"(?<![\w.-])([\w.-]+)\s*[=:]\s*", re.ASCII)
# 0.4.0's pair patterns, kept as they shipped so masking stays a superset of 0.4.0 by construction: the quoted values
# span lines, and a value is consumed whole, so a pair inside a secret token cannot split it. The one edit is the bound
# on a bracketed value: an unclosed ``[`` would scan to the end of its line from every key. Past the bound the value
# falls to the bare alternative, and the strict pass masks a sensitive one to the end of its line anyway
_TEXT_QUOTED_PAIR_V04 = re.compile(
    r"""(["'])([^"'\\\n]*)\1(\s*:\s*)"""
    r"""(?:(["'])(?:(?!\4)[^\\]|\\.)*\4|\[[^\]\n]{0,256}+\]|\([^)\n]{0,256}+\)|[^\s,}\]{\[]+)"""
)
_TEXT_PAIR_V04 = re.compile(
    r"(?<![\w.-])([\w.-]+)(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|\[[^\]\n]{0,256}+\]|\([^)\n]{0,256}+\)|(?:(?:Bearer|Basic|Digest|Token)\s+)?[^\s,;&'\"]+)",
    re.ASCII,
)
# no credential after ``token``: an ordinary word (``Token expired``, ``FROM Token WHERE``), a plain, Capitalised or
# UPPER run of 16 letters at most between punctuation, or an ASCII operator (``token >= 5``). Anything else is masked.
# The opening run is possessive: both punctuation classes hold quotes, so backtracking between them is quadratic
_ENGLISH_AFTER_TOKEN = (
    r"""(?:[(\["'{<]*+(?:[A-Za-z]?[a-z]{0,15}|[A-Z]{1,16})[)\]"'}>,;.:!?]*|[!-/:-@\[-`{-~]+)(?:\s|$)"""
)
# sharpit widening: a scheme's credential with no key before it; schemes match in any case (RFC 9110) and may name the
# word ``token`` (``bearer token abc``). The word checked after ``token`` is not consumed: it can open the next match
_TEXT_AUTH_SCHEME = re.compile(
    r"(?<![\w-])((?i:Bearer|Basic)(?:\s++(?i:Token))?"
    rf"|(?i:Token)(?=\s++(?!{_ENGLISH_AFTER_TOKEN})))\s+\S+",
    re.ASCII,
)
# the JWT segments in free text. A run with no later segment is consumed too and left as it is: a restart at each
# ``eyJ`` inside it is quadratic and would fail on the same segments
_TEXT_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}+(\.[A-Za-z0-9_-]{8,}+\.[A-Za-z0-9_-]++)?")
_TEXT_TOKEN = re.compile(r"\S+")
_TOKEN_LEAD = "\"'([{<"
_TOKEN_TRAIL = "\"')]}>,;.:!?"
# SQLAlchemy StatementError: "[parameters: ...]" runs to the last "]" on its line (bind tuples nest brackets), or to
# the end of the line when a length cap cut the closing "]" off (the class stops at the newline: no "$" anchor)
_SQL_PARAMETERS = re.compile(r"\[parameters: (?:[^\n]*\]|[^\n]*)", re.MULTILINE)
_SQL_PARAMETERS_MASKED = f"[parameters: {MASK}]"
_AUTH_SCHEME_MASKED = rf"\1 {MASK}"
_QUOTED_PAIR_MASKED = rf"\g<0>\1{MASK}\1"
_PAIR_MASKED = rf"\g<0>{MASK}"
_PAIR_VALUE_MASKED = rf"\g<1>{MASK}"
_PAIR_TOKEN = re.compile(r"[^\s,;&'\"]+")  # 0.4.0's bare value: where a statement's value ends
# a statement's ``name = name`` is SQL (0.4.0 shows it); a colon after a name is no operator SQL puts before a value
_TEXT_COLON_PAIR = re.compile(r"(?<![\w.-])([\w.-]+)\s*:=?\s*", re.ASCII)


def _shared_ends(old: str, new: str) -> tuple[int, int]:
    """How many characters ``old`` and ``new`` share at each end. A ``*`` is never shared: it may be a value's own."""
    limit = min(len(old), len(new))
    head = 0
    while head < limit and old[head] == new[head] and old[head] != "*":
        head += 1
    tail = 0
    while tail < limit - head and old[-1 - tail] == new[-1 - tail] and old[-1 - tail] != "*":
        tail += 1
    return head, tail


def _unedited(text: str, edits: Sequence[tuple[int, int, str]]) -> list[tuple[int, int, int]]:
    """The ``(start, end, shift)`` runs of ``text`` that ``edits`` leave in place, ascending."""
    runs: list[tuple[int, int, int]] = []
    cursor = shift = 0
    for start, end, replacement in edits:
        old = text[start:end]
        if old != replacement:
            head, tail = _shared_ends(old, replacement)
            runs.append((cursor, start + head, shift))
            shift += len(replacement) - len(old)
            cursor = end - tail
    runs.append((cursor, len(text), shift))
    return runs


def _kept_in(kept: list[tuple[int, int, int]], runs: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """``kept`` cut down to ``runs``. Both ascend, so a segment behind a run is never read again: one walk."""
    survivors: list[tuple[int, int, int]] = []
    first = 0
    for start, end, shift in runs:
        while first < len(kept) and kept[first][0] + kept[first][2] <= start:
            first += 1
        index = first
        while start < end and index < len(kept) and kept[index][0] < end:
            output, raw, length = kept[index]
            low, high = max(output, start), min(output + length, end)
            survivors.append((low + shift, raw + low - output, high - low))
            index += 1
    return survivors


class Tracked:
    """Text under rewrite that can say which raw characters survived. Each pass reads what the last one wrote.

    ``track=False`` keeps no positions: the same passes at the cost of the passes, which is how free text runs.
    """

    def __init__(self, text: str, track: bool = True) -> None:
        self.text = text
        self._track = track
        self._raw_length = len(text)
        self._kept = [(0, 0, len(text))] if text else []  # (output start, raw start, length), ascending in both

    def apply(self, edits: Sequence[tuple[int, int, str]]) -> None:
        """Replace each ``(start, end, replacement)``, ascending and disjoint, in the current text."""
        if not edits:
            return
        text = self.text
        if self._track:
            self._kept = _kept_in(self._kept, _unedited(text, edits))
        parts: list[str] = []
        cursor = 0
        for start, end, replacement in edits:
            parts += (text[cursor:start], replacement)
            cursor = end
        parts.append(text[cursor:])
        self.text = "".join(parts)

    def sub(self, pattern: re.Pattern[str], repl: str | Callable[[re.Match[str]], str]) -> None:
        """``pattern.sub(repl, text)``, tracked."""
        if not self._track:
            self.text = pattern.sub(repl, self.text)
            return
        edits: list[tuple[int, int, str]] = []
        for found in pattern.finditer(self.text):
            replacement = repl(found) if callable(repl) else found.expand(repl)
            if replacement != found[0]:  # most tokens: a pass that changes nothing costs its read alone
                edits.append((found.start(), found.end(), replacement))
        self.apply(edits)

    def hidden(self) -> list[tuple[int, int]]:
        """The raw ``(start, end)`` runs that did not survive, ascending. With no positions, all of it: fail closed."""
        if not self._track:
            return [(0, self._raw_length)]
        spans: list[tuple[int, int]] = []
        at = 0
        for _, raw, length in self._kept:
            if raw > at:
                spans.append((at, raw))
            at = raw + length
        if at < self._raw_length:
            spans.append((at, self._raw_length))
        return spans


def _mask_segments(path: str) -> str:
    if _SECRET_HINT.search(path) is None:  # no segment holds a hint the whole path does not
        return str(path)  # a framework's own str subclass stays out of the record
    return "/".join(MASK if _is_secret_word(seg) else seg for seg in path.split("/"))


# A session id is a secret wherever it travels; a matrix parameter carries it as ``;jsessionid=...``
_SESSION_ID_NAMES = frozenset({"jsessionid", "phpsessid", "session", "sessionid", "sid"})


def _is_matrix_secret_name(decoded: str) -> bool:
    return is_sensitive_key(decoded) or decoded.strip().lower() in _SESSION_ID_NAMES


# whole words, singular or plural: any character that is not a letter ends one, so ``author`` and ``keyword`` hold none
_CREDENTIAL_WORDS = re.compile(
    r"(?<![^\W\d_])(?:password|passwd|passphrase|pwd|secret|token|credential|authorization|cookie"
    r"|(?:api|secret|access|private)[\W\d_]*key|session|sessionid|jsessionid|phpsessid|sid|auth|jwt|bearer)"
    r"s?(?![^\W\d_])",
    re.IGNORECASE,
)
_CASE_CHANGE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def is_credential_name(name: str) -> bool:
    """Whether a request parameter is named like a credential. It decides on a row, never on what is masked."""
    # the name as it is too: BootUI skips ``passWord``, which is two words once split at the change of case
    return any(_CREDENTIAL_WORDS.search(text) for text in (name, _CASE_CHANGE.sub(" ", name)))


def _mask_matrix_parameter(parameter: str, every: bool) -> str:
    name, sep, value = parameter.partition("=")
    decoded = unquote_plus(name)
    if not sep:
        return MASK if every or _is_matrix_secret_name(decoded) else parameter
    if every or _is_matrix_secret_name(decoded) or is_secret_value(unquote_plus(value)):
        return f"{name}={MASK}"
    return parameter


# the last word of a path segment's name. Narrower than ``is_sensitive_key``: ``author``, ``monkey`` and
# ``partition_key`` are ordinary path names, and a hidden value cannot be searched for
_SECRET_LAST_WORD = re.compile(
    r"(?:^|[_.-])(?:password|passwd|pwd|passphrase|secret|token|credentials?|apikey|(?:api|access|private|secret)[_.-]key)$",
    re.IGNORECASE,
)


# a route template: a placeholder in the name, or a value of placeholders with at most a separator between them
_PLACEHOLDER = re.compile(r"\{[a-z_]\w*(?::[a-z_]\w*)?\}", re.IGNORECASE | re.ASCII)
_PLACEHOLDERS = re.compile(f"(?:{_PLACEHOLDER.pattern}[.,_~-]?)+", re.IGNORECASE | re.ASCII)


def _mask_named_value(pair: str) -> str:
    name, sep, value = pair.partition("=")
    if "{" in pair and (
        _PLACEHOLDER.search(name) or _PLACEHOLDERS.fullmatch(value)
    ):  # two routes that differ in it must not become one
        return pair
    decoded = unquote_plus(name).strip()
    # the name as it is too: ``passWord`` is two words once split at the change of case
    named = any(_SECRET_LAST_WORD.search(text) for text in (decoded, _CASE_CHANGE.sub("_", decoded)))
    return f"{name}={MASK}" if sep and (named or is_secret_value(unquote_plus(value))) else pair


def _mask_named_segment(segment: str) -> str:
    """Mask the value of a segment written ``name=value``, before any ``;``."""
    head, sep, rest = segment.partition(";")
    if "=" not in head:
        return segment
    return "&".join(map(_mask_named_value, head.split("&"))) + sep + rest


def _mask_segment_matrix(segment: str, every: bool) -> str:
    """Mask the ``&``/``;``-separated parameters after a segment's first ``;``, keeping its name and separators."""
    head, sep, rest = segment.partition(";")
    if not sep:
        return segment
    parts = re.split("([&;])", rest)  # the separators stay in the list, so they survive the join
    return (
        head + sep + "".join(part if part in ("", "&", ";") else _mask_matrix_parameter(part, every) for part in parts)
    )


def _hide_segment_matrix(segment: str) -> str:
    head, *params = segment.split(";")
    return ";".join([head, *(f"{p.partition('=')[0]}={MASK}" if "=" in p else MASK for p in params)])


def _mask_parameters(path: str, every: bool | None) -> str:
    """The named values, the URLs, then the matrix parameters of ``path``; ``every`` is None: each parameter whole.

    In this order: a password in a URL may hold a ``;``, and matrix masking would take its ``@`` away."""
    if "=" in path:
        path = "/".join(map(_mask_named_segment, path.split("/")))
    path = mask_path_urls(path, _ORACLE_LOGIN)
    if ";" not in path:
        return path
    return "/".join(
        _hide_segment_matrix(segment) if every is None else _mask_segment_matrix(segment, every)
        for segment in path.split("/")
    )


def _mask_pairs(pattern: re.Pattern[str], masked: str, tracked: Tracked, value: re.Pattern[str] | None = None) -> None:
    """Mask the value of each sensitive key in ``tracked``, to the end of its line, or to the end of ``value`` there.

    The pattern matches a key and its separator alone, so a key inside another pair's value is still read as a key.
    """
    text = tracked.text
    edits: list[tuple[int, int, str]] = []
    position = 0
    while found := pattern.search(text, position):
        position = found.end()
        name = found.group(found.lastindex or 0)
        if _is_pair_key(name) or _is_secret_header(name):  # Cookie: session=abc
            if value is None:
                line_end = text.find("\n", position)
                end = len(text) if line_end < 0 else line_end
            elif bounded := value.match(text, position):
                end = bounded.end()
            else:  # no value after the key: nothing to hide
                continue
            edits.append((found.start(), end, found.expand(masked).replace(name, _shown_key(name), 1)))
            position = end
    tracked.apply(edits)


def _mask_pair_v04(m: re.Match[str]) -> str:
    if not (_is_pair_key(m.group(1)) or _is_secret_header(m.group(1))):  # Cookie: session=abc
        return m.group(0)
    value = m.group(3)
    quote = value[0] if value[:1] in ("'", '"') else ""
    return f"{_shown_key(m.group(1))}{m.group(2)}{quote}{MASK}{quote}"


def _mask_quoted_pair_v04(m: re.Match[str]) -> str:
    if not _is_pair_key(m.group(2)):
        return m.group(0)
    quote = m.group(4) or m.group(1)  # a bare value takes the key's quote
    return f"{m.group(1)}{m.group(2)}{m.group(1)}{m.group(3)}{quote}{MASK}{quote}"


def _mask_jwt(m: re.Match[str]) -> str:
    return MASK if m.group(1) else m.group(0)


def _mask_token(m: re.Match[str]) -> str:
    token = m.group(0)
    if _SECRET_HINT.search(token) is None:  # what ``is_secret_value`` reads first: below, no other answer is possible
        return token
    stripped = token.lstrip(_TOKEN_LEAD)
    core = stripped.rstrip(_TOKEN_TRAIL)
    lead, trail = token[: len(token) - len(stripped)], stripped[len(core) :]
    if not core or MASK in core:  # already masked by an earlier rule (userinfo, key=value)
        return token
    if _is_secret_word(core):
        return f"{lead}{MASK}{trail}"
    if "/" in core:  # a path such as an access-log "GET /reset/<jwt>"
        return f"{lead}{_mask_segments(core)}{trail}"
    return token


def _mask_glued(m: re.Match[str]) -> str:
    """A mask vouches for nothing glued to it. The last pass only: it can remove a key an earlier pass must read."""
    token = m.group(0)
    if MASK not in token:
        return token
    return MASK.join(MASK if _is_secret_word(part.strip(_GLUED_EDGES)) else part for part in token.split(MASK))


def _mask_tokens(tracked: Tracked) -> None:
    """The token pass. ``_mask_token`` returns a word with no hint unchanged, so only the words that hold one are read.

    Each word is found from a hint: its run backwards gives its start, its run forwards its end, so it is the word the
    pass over every word reads there. A text with many such words takes that pass instead: the output is the same.
    """
    text = tracked.text
    found = _WORD_HINT.search(text)
    if found is None:
        return
    # Exactness depends on _mask_token returning a word unchanged when it holds no hint.
    backwards = text[::-1]
    last = len(text) - 1
    edits: list[tuple[int, int, str]] = []
    for _ in range(_HINTED_WORDS_MAX):
        back = last - found.start()
        run = _TEXT_TOKEN.match(backwards, back)
        word = run and _TEXT_TOKEN.match(text, len(text) - run.end())
        if not word:  # a hint holds no space, so a word is always there; if not, the pass over every word is safe
            break
        replacement = _mask_token(word)
        if replacement != word[0]:
            edits.append((word.start(), word.end(), replacement))
        found = _WORD_HINT.search(text, word.end())
        if found is None:
            tracked.apply(edits)
            return
    tracked.sub(_TEXT_TOKEN, _mask_token)


def mask_shown(text: str) -> str:
    """The last two passes, on the text as it is shown. They run after every rule that reads a key, so they can only
    hide more."""
    tracked = Tracked(text, track=False)
    _mask_shown(tracked)
    return tracked.text


def _mask_shown(tracked: Tracked) -> None:
    if _may_hold_oracle_login(tracked.text):
        tracked.sub(_ORACLE_LOGIN, _mask_oracle_login)
    if "%" in tracked.text and PATH_URL_HINT.search(tracked.text) is not None:
        tracked.apply(url_credential_edits(tracked.text, _ORACLE_LOGIN, decoded=True))
    lowered = tracked.text.lower()
    if "bootui" in lowered:
        tracked.sub(_ASSESSMENT_PAIR, _PAIR_VALUE_MASKED)
    if "nexus" in lowered:
        tracked.sub(_NEXUS_IQ_USER_PAIR, _PAIR_VALUE_MASKED)


_GLUED_EDGES = f"{_TOKEN_LEAD}{_TOKEN_TRAIL}="  # a key's ``=`` beside a mask is no connection-string credential
_SECRET_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"})


def _is_secret_header(name: str) -> bool:
    """A secret header's name, alone or as the last segment of a dotted name (``request.Cookie``): the text pair
    patterns read dots as name characters, so ``do.Cookie: session=x`` is the Cookie header with a prefix."""
    return name.rpartition(".")[2].lower() in _SECRET_HEADERS


def _shown_key(name: str) -> str:
    """``name`` as a masked pair shows it. The prefix of a dotted secret header is hidden too: it may be a value glued
    to the header (``<token>.set-cookie:``), which 0.4.0's token pass hid with the rest (owner, 2026-11-08)."""
    prefix, dot, header = name.rpartition(".")
    return f"{MASK}{dot}{header}" if prefix and header.lower() in _SECRET_HEADERS else name


# ---- Binding literals ----------------------------------------------------------------------------------------------
# Port of BootUI's ``MessageExposure.scrubBindingLiterals``: the user-input literal a framework message quotes is
# replaced after the secret passes, in a fixed order, each pattern tied to one message grammar. The Java grammars
# (Spring ``rejected value [..]``, Jackson, ``For input string``) do not occur in Python; the grammars of CPython
# 3.12-3.14 and Pydantic v2 take their place. Every pattern starts at a fixed phrase, or consumes the literal it starts,
# so a scan is linear in the text. A plain literal in an arbitrary message is not a binding-literal form and stays.
_LITERAL = r"""b?(['"])(?:(?!\2)[^\\\r\n]|\\.)*+\2?"""  # a Python repr: its quote, escapes, and a closing quote if any


def _quoted_mask(m: re.Match[str]) -> str:
    return f"{m[1]}{m[2]}{MASK}{m[2]}"


def _after_enum_literal(m: re.Match[str]) -> str:
    """A repr or number is the input only when ``is not a valid <Enum>`` follows it; any other is kept as written."""
    if not m[2]:
        return m[0]
    return f"{m[1]}{MASK}{m[1]}{m[2]}" if m[1] else f"{MASK}{m[2]}"


_INT_LITERAL = re.compile(rf"(\binvalid literal for int\(\) with base \d+: ){_LITERAL}")
_FLOAT_LITERAL = re.compile(rf"(\bcould not convert string to float: ){_LITERAL}")
_TIME_DATA = re.compile(rf"(\btime data ){_LITERAL}")
_UNCONVERTED_DATA = re.compile(r"(\bunconverted data remains:)[^\r\n]*")
_ISOFORMAT = re.compile(rf"(\bInvalid isoformat string: ){_LITERAL}")
# consumes every repr and number so a scan never restarts inside one; only one followed by the Enum message is replaced
_ENUM_INPUT = re.compile(
    r"""(?<![\w'"])(?:b?(['"])(?:(?!\1)[^\\\r\n]|\\.)*+\1?|-?\d+(?:\.\d+)?)( is not a valid [A-Za-z_])?"""  # NOSONAR - one anchored grammar; splitting it would change which text is masked  # noqa: E501
)
_PYDANTIC_INPUT_VALUE = re.compile(r"(\binput_value=)(?:[^\r\n]*(, input_type=)|[^\r\n]*)")
_PYDANTIC_CUSTOM_MESSAGE = re.compile(
    r"(\b(?:Value error|Assertion failed), )(?s:.*?( \[type=(?:value_error|assertion_error))|.*)"
)
# Pydantic v2 location line (``key``, ``c.<key>``, ``d.0.<key>``) before its indented message: a dict key is caller
# input and text cannot tell it from a field name, so every segment is hidden except a request location, an index or
# ``[key]``. The line stops before ``\r``, so CRLF text keeps its line endings.
_PYDANTIC_LOC = re.compile(r"(?m)^(\S[^\r\n]*+)(?=\r?\n {2}\S)")
_LOC_KEPT = frozenset({"body", "query", "path", "header", "cookie", "[key]"})
_FOUND_AT = re.compile(r"(\bfound `)[^\r\n]*?(` at \d+)")
_FOUND_END = re.compile(r"` at \d+")
_LINE_BREAK = re.compile(r"(\r\n|\r|\n)")


class _Substitutes(Protocol):
    def sub(self, repl: Callable[[re.Match[str]], str], string: str, /) -> str: ...


class _FoundAtScan:
    """``_FOUND_AT.sub`` in linear time: a lazy scan from each ``found ` `` that has no end on its line is quadratic.

    A start with an end later on its line always matches, so only the text up to the line's last end is scanned.
    """

    pattern = _FOUND_AT.pattern

    @staticmethod
    def sub(repl: Callable[[re.Match[str]], str], string: str, /) -> str:
        parts = _LINE_BREAK.split(string)  # lines at even indexes, their breaks at odd ones
        for index in range(0, len(parts), 2):
            line = parts[index]
            ends = list(_FOUND_END.finditer(line))
            if not ends:
                continue
            last = ends[-1]
            out: list[str] = []
            cursor = 0
            for found in _FOUND_AT.finditer(line, 0, last.end()):
                out += (line[cursor : found.start()], repl(found))
                cursor = found.end()
            parts[index] = "".join(out) + line[cursor:]
        return "".join(parts)


_UUID_CHAR = _FoundAtScan()


def _after_loc_head(m: re.Match[str]) -> str:
    return ".".join(s if s.isdigit() or s in _LOC_KEPT else MASK for s in m[1].split("."))


_BINDING_LITERALS: tuple[tuple[_Substitutes, Callable[[re.Match[str]], str]], ...] = (
    (_PYDANTIC_LOC, _after_loc_head),
    (_UUID_CHAR, lambda m: f"{m[1]}{MASK}{m[2]}"),
    (_INT_LITERAL, _quoted_mask),
    (_FLOAT_LITERAL, _quoted_mask),
    (_TIME_DATA, _quoted_mask),
    (_UNCONVERTED_DATA, lambda m: f"{m[1]} {MASK}"),
    (_ISOFORMAT, _quoted_mask),
    (_ENUM_INPUT, _after_enum_literal),
    (_PYDANTIC_INPUT_VALUE, lambda m: f"{m[1]}{MASK}{m[2] or ''}"),
    (_PYDANTIC_CUSTOM_MESSAGE, lambda m: f"{m[1]}{MASK}{m[2] or ''}"),
)


# A pattern can only match text that holds one of these phrases, so a text without them skips the pattern's scan.
_NEEDLES: dict[_Substitutes, tuple[str, ...]] = {
    _PYDANTIC_LOC: ("\n  ",),
    _UUID_CHAR: ("found `",),
    _INT_LITERAL: ("invalid literal for int() with base ",),
    _FLOAT_LITERAL: ("could not convert string to float: ",),
    _TIME_DATA: ("time data ",),
    _UNCONVERTED_DATA: ("unconverted data remains:",),
    _ISOFORMAT: ("Invalid isoformat string: ",),
    _ENUM_INPUT: (" is not a valid ",),  # a repr or number without the Enum message is kept as written
    _PYDANTIC_INPUT_VALUE: ("input_value=",),
    _PYDANTIC_CUSTOM_MESSAGE: ("Value error, ", "Assertion failed, "),
}


def scrub_binding_literals(text: str | None) -> str | None:
    """``text`` with the user-input literal of each recognized binding message replaced by the mask."""
    if not text:
        return text
    for pattern, replacement in _BINDING_LITERALS:
        if any(needle in text for needle in _NEEDLES[pattern]):
            text = pattern.sub(replacement, text)
    return text


# ---- the last step of an output ------------------------------------------------------------------------------------
# No rule may read a result of ``more``: a rule that hides a value whole would miss the sign it looks for
# (tests/masking/test_outgoing.py). A key can hold the mark already: a rule that hides numbers leaves its letters.
_AWS_KEY = r"(?:AKIA|ASIA)[A-Z0-9*]{16,}"
_VENDOR_KEY = rf"(?:{'|'.join(map(re.escape, _VENDOR_PREFIXES))})[A-Za-z0-9_*-]{{16,}}"
_GLUED_KEY = re.compile(f"(?:{_AWS_KEY}|{_VENDOR_KEY})+")
# in a match that is shown: a vendor key directly after a letter or a digit would have hidden the match
_KEY_INSIDE = re.compile(f"(?<=.){_AWS_KEY}|(?<=[_*-]){_VENDOR_KEY}")
KEY_SIGNS = ("PRIVATE", "AKIA", "ASIA", *_VENDOR_PREFIXES)  # ``more`` changes no text without one of them
_LONE_SMALL_LETTER = re.compile(r"[A-Z0-9*][a-z][A-Z0-9*]")
_PEM_KEY = re.compile(r"PRIVATE[ \t\r\n]+KEY")
_PEM_JOINT = _PEM_LABEL + "\t\r\n"
_PEM_BODY = f"{_PEM_JOINT}abcdefghijklmnopqrstuvwxyz+/=-"


def _is_key(m: re.Match[str]) -> bool:
    """Directly after a letter or a digit a prefix can be the end of a word (``task_test_suite_for_payments``). There a
    vendor key needs a part between ``_`` and ``-`` with a capital and a small letter that stands alone between
    capitals or digits, and an AWS key after a capital needs a digit."""
    before = m.string[m.start() - 1 : m.start()]
    if not before.isalnum():
        return True
    if m[0].startswith(("AKIA", "ASIA")) and (not before.isupper() or re.search("[0-9*]", m[0])):
        return True
    return any(_LONE_SMALL_LETTER.search(part) and re.search("[A-Z]", part) for part in re.split("[_-]", m[0]))


def _mask_key_inside(key: re.Match[str]) -> str:
    return MASK if _is_key(key) else key[0]


def _mask_glued_key(m: re.Match[str]) -> str:
    """The mark, or the word that only ends like a prefix, with a key behind it hidden (``task_test_upload_<key>``)."""
    if _is_key(m):
        return MASK
    return _KEY_INSIDE.sub(_mask_key_inside, m[0])


def _private_key_start(text: str) -> int:
    """Where the first private key starts, or the length of ``text``. An earlier rule can have hidden the start of its
    marker, or the marker whole: then its footer tells that the lines before it are the key. Each search starts past the
    last marker, so it stays linear."""
    start = 0
    for key in _PEM_KEY.finditer(text):
        label = text[start : key.start()]
        for opener in ("BEGIN", MASK):
            begin = label.rfind(opener)
            if begin >= 0 and not label[begin + len(opener) :].strip(_PEM_JOINT):
                return start + begin
        if text.startswith(("-----", " BLOCK-----"), key.end()):
            end = label.rfind("END")
            footer = end >= 0 and not label[end:].strip(_PEM_JOINT)
            return start + (len(label.rstrip(_PEM_BODY)) if footer else len(label))
        start = key.end()
    return len(text)


def more(text: str) -> str:
    """``text``, which is about to leave, with two things hidden that the rules above show: a key glued to a name, and a
    private key, from its marker to the end. It hides and decides nothing else."""
    shown = _GLUED_KEY.sub(_mask_glued_key, text)
    start = _private_key_start(shown)
    if start < len(shown):
        shown = shown[:start] + MASK
    # a new mark can complete a key before it
    return text if shown == text else _GLUED_KEY.sub(_mask_glued_key, shown)


def _key_text(key: bytes | None) -> str:
    """What the key looks like in a text. A generated key is random bytes and has no such form: nothing can show it."""
    try:
        return key.decode("utf-8") if key else ""
    except UnicodeDecodeError:
        return ""


# ---- SecretMasker --------------------------------------------------------------------------------------------------
class Masker:
    """Decides what the UI sees for a (name, value) pair under the live exposure policy."""

    def __init__(
        self,
        exposure: Exposure,
        mask_secrets: bool,
        token: str | None = None,
        capture_parameters: bool = False,
        identity_key: bytes | None = None,
    ) -> None:
        self._exposure = exposure
        self._mask_secrets = mask_secrets
        self._token = (token or "").strip()
        # SQL bind values are never shown under METADATA_ONLY, whatever the capture setting
        self.capture_parameters = capture_parameters and exposure is not Exposure.METADATA_ONLY
        self.identity_key = identity_key

    @property
    def identity_key(self) -> bytes | None:
        return self._identity_key

    @identity_key.setter
    def identity_key(self, key: bytes | None) -> None:
        self._identity_key = key
        self._never_shown = tuple(secret for secret in (self._token, _key_text(key)) if secret)

    @property
    def hides_secrets(self) -> bool:
        """Whether a text is masked before it is shown: not under ``FULL``, nor with secret masking switched off."""
        return self._exposure is Exposure.METADATA_ONLY or (self._exposure is Exposure.MASKED and self._mask_secrets)

    def holds_never_shown(self, text: str) -> bool:
        """Whether ``text`` contains sharpit's own token or identity key."""
        return any(secret in text for secret in self._never_shown)

    def masked_twin(self) -> Masker:
        """Return a fresh ``MASKED`` twin with secret masking on, keeping this masker's token and identity key."""
        return Masker(Exposure.MASKED, True, self._token, identity_key=self.identity_key)

    def mask(self, name: str, value: object) -> tuple[object | None, bool]:
        """Return ``(display_value, masked)``."""
        # sharpit's own token and identity key are never shown, whatever the mask setting or exposure: one grants the
        # whole console, the other lets a guess at a hidden name be checked. Any value that contains one is masked whole
        # (a URL or padded copy would leak it otherwise).
        if self._never_shown and value is not None and self._exposure is not Exposure.METADATA_ONLY:
            text = str(value)
            if any(secret in text for secret in self._never_shown):
                return MASK, True
        if self._exposure is Exposure.FULL:
            return value, False
        if self._exposure is Exposure.METADATA_ONLY:
            return None, False
        if value is None:
            return None, False
        if hasattr(value, "get_secret_value"):  # pydantic SecretStr / SecretBytes, always masked
            return MASK, True
        if not self._mask_secrets:
            return value, False
        if is_sensitive_key(name) or (isinstance(value, str) and is_secret_value(value)):
            return MASK, True
        return value, False

    def _run_passes(self, tracked: Tracked, strict: bool, final: bool = True) -> None:
        """The one pass chain. ``strict`` adds the two passes that guess a value runs to the end of its line. ``final``
        is false for the spans of a statement: the last two passes read the rendered text instead."""
        for secret in self._never_shown:
            tracked.sub(re.compile(re.escape(secret)), MASK)
        if self._exposure is Exposure.FULL:
            return
        if not self.capture_parameters:
            tracked.sub(_SQL_PARAMETERS, _SQL_PARAMETERS_MASKED)
        if not self._mask_secrets:
            return
        tracked.sub(_TEXT_USERINFO, f"://{MASK}@")
        # 0.4.0's text pipeline, in its order; its JWT and token passes are the linear forms below, same output
        tracked.sub(_TEXT_QUOTED_PAIR_V04, _mask_quoted_pair_v04)
        tracked.sub(_TEXT_PAIR_V04, _mask_pair_v04)
        tracked.sub(_TEXT_JWT, _mask_jwt)
        _mask_tokens(tracked)
        # the strict pass over that output: whatever either masks stays masked
        tracked.sub(_TEXT_USERINFO, f"://{MASK}@")
        if strict:
            _mask_pairs(_TEXT_QUOTED_PAIR, _QUOTED_PAIR_MASKED, tracked)
            _mask_pairs(_TEXT_PAIR, _PAIR_MASKED, tracked)
        tracked.sub(_TEXT_AUTH_SCHEME, _AUTH_SCHEME_MASKED)
        if not strict and _may_hold_sensitive_key(tracked.text):
            # a statement: each colon key is still re-read, its value bounded to one token (``x = pwd:=v`` hides ``v``).
            # After the scheme pass: a value that opens with ``Token`` would hide the word and leave the credential
            _mask_pairs(_TEXT_COLON_PAIR, _PAIR_MASKED, tracked, _PAIR_TOKEN)
        tracked.sub(_TEXT_JWT, _mask_jwt)
        _mask_tokens(tracked)
        if MASK in tracked.text:
            tracked.sub(_TEXT_TOKEN, _mask_glued)  # last: every pass above that reads a key has read it
        if final:
            _mask_shown(tracked)

    def mask_text(self, text: str | None) -> str | None:
        """Mask secrets inside free text: log lines, exception messages, SQL errors (spec §11)."""
        if text is None or self._exposure is Exposure.METADATA_ONLY:
            return None
        tracked = Tracked(text, track=False)
        self._run_passes(tracked, strict=True)
        return tracked.text

    def mask_name(self, name: str) -> str:
        """``mask_text`` for a name of the host, which is metadata: ``METADATA_ONLY`` withholds free text and shows
        names, so there its ``MASKED`` twin reads them. Never the raw name instead of a withheld text."""
        shown = self.mask_text(name)
        return (self.masked_twin().mask_text(name) or "") if shown is None else shown

    def scrub_literals(self, text: str | None) -> str | None:
        """``text`` with the binding literals of framework messages scrubbed; ``FULL`` shows it as written, whatever
        the secret-mask setting (ported: ``ExceptionsService.displayMessage``, which scrubs the exposed text)."""
        return text if self._exposure is Exposure.FULL else scrub_binding_literals(text)

    def mask_spans(self, text: str, strict: bool = True, view: Tracked | None = None) -> list[tuple[int, int]] | None:
        """The raw ``(start, end)`` runs the passes hide in ``text``; ``view``, a tracked text over it, is read instead.

        ``None`` under ``METADATA_ONLY``, where nothing is shown: ``[]`` would read as nothing to hide.
        """
        if self._exposure is Exposure.METADATA_ONLY:
            return None
        tracked = Tracked(text) if view is None else view
        self._run_passes(tracked, strict, final=strict)  # relaxed spans are a statement's, which is rendered from them
        return tracked.hidden()

    def mask_statement(self, text: str) -> str | None:
        """``mask_text`` for a statement: its literals are gone, so no value's end is left to guess (spec §3)."""
        if self._exposure is Exposure.METADATA_ONLY:
            return None
        tracked = Tracked(text, track=False)
        self._run_passes(tracked, strict=False)
        return tracked.text

    def _mask_path_segments(self, path: str) -> str:
        if self._never_shown:
            path = "/".join(
                MASK if any(secret in seg for secret in self._never_shown) else seg for seg in path.split("/")
            )
        if self._exposure is Exposure.FULL or not self._mask_secrets:
            return path
        return _mask_segments(path)

    def mask_path(self, path: str) -> str:
        """Replace each URL path segment that looks like a secret (a JWT in ``/reset/<jwt>``) with the mask."""
        path = self._mask_path_segments(path)
        return mask_path_urls(path, _ORACLE_LOGIN) if self.hides_secrets else path

    def mask_request_path(self, path: str) -> str:
        """``mask_path`` plus the matrix parameters of a URL request path (BootUI ``UriMasking.maskPath``).

        The value of a segment written ``name=value`` is masked when its name ends in a credential word or its value
        is secret-shaped.

        A ``;name=value`` parameter is masked when its name is sensitive or its value is secret-shaped; a bare sensitive
        ``;name`` is masked whole. Segment names stay visible. Under METADATA_ONLY every matrix value is masked
        (stricter than BootUI), with secret masking on or off; under MASKED only with secret masking on; FULL is
        untouched. Only for request paths: text and file patterns use ``mask_path``.
        """
        path = self._mask_path_segments(path)
        if not self.hides_secrets:
            return path
        return _mask_parameters(path, self._exposure is Exposure.METADATA_ONLY)

    def mask_path_every_matrix(self, path: str) -> str:
        """``mask_path`` with every ``;name=value`` matrix parameter masked whole (traces and journal)."""
        path = self._mask_path_segments(path)
        shown, masked = self.mask("password", "x")
        if shown is None or masked:  # the callers' former reveal probe: a console secret "x" keeps masking
            return _mask_parameters(path, None)
        return mask_path_urls(path, _ORACLE_LOGIN) if self.hides_secrets else path

    def mask_query(self, query: str) -> str | None:
        """Mask each ``name=value`` pair of a raw query string by name and by value; the raw name is kept.

        Port of BootUI ``UriMasking.maskQueryString``: ``%70assword=hunter2&page=2`` -> ``%70assword=******&page=2``.
        """
        if self._exposure is Exposure.METADATA_ONLY:
            return None
        pairs = query.split("&")
        for i, pair in enumerate(pairs):
            raw_name, sep, raw_value = pair.partition("=")
            if not sep:  # a bare part (``?<token>``) is a value with no name: masked whole by value
                if self.mask("", unquote_plus(raw_name))[1]:
                    pairs[i] = MASK
            elif raw_value and self.mask(unquote_plus(raw_name), unquote_plus(raw_value))[1]:
                pairs[i] = f"{raw_name}={MASK}"
        return "&".join(pairs)

    def mask_header(self, name: str, values: Sequence[str]) -> tuple[list[str], bool]:
        """Return ``(display_values, masked)`` for one HTTP header; credentials headers are masked by name."""
        if self._exposure is Exposure.METADATA_ONLY:
            return [], False
        key = "authorization" if name.lower() in _SECRET_HEADERS else name  # mask() treats it as a sensitive key
        shown: list[str] = []
        masked = False
        for value in values:  # one loop, no generator: this runs for every header of every request
            display, hidden = self.mask(key, value)
            shown.append(str(display))
            masked = masked or hidden
        return shown, masked
