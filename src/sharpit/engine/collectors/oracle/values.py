"""Values of the ``oracle`` panel: exact counters, units, and what of a text may be shown."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from sharpit.engine.masking import MASK, Exposure, Masker, mask_shown

_MAX_TEXT = 400
_MAX_DIGITS = 200  # an Oracle NUMBER has at most 126 digits before the point
_EXACT_FLOAT = 2**53  # from here on a float may stand for a neighbour of the number the server sent
_DIGITS = re.compile(r"\d+")
# How many bytes V$SESSION keeps of what a client says of itself (Oracle Database Free 23.26; the 48 is documented for
# older servers). A character that does not fit can leave up to three of them free. A client identifier is never cut:
# the server refuses one of more than 64 bytes.
_KEPT = {"module": (64,), "action": (64,), "program": (48, 84), "machine": (64,)}
# C0/C1 control characters outside \s (\x09-\x0d, \x1c-\x1f, \x85), plus \s
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\s]+")
_SCHEME = re.compile(r"[a-z][\w+.-]*://", re.IGNORECASE | re.ASCII)
_USER_PARAMETER = re.compile(r"([?&;]user(?:name)?=)[^&;\s]*", re.IGNORECASE)
# the masker has these pairs too, but not when values are shown in full or masking is off
_PASSWORD = re.compile(
    r"""((?:passw(?:or)?d|pwd)["'\\]*+\s*+(?::?=>?|:)\s*+)(?:"[^"]*"?|'[^']*'?|[^\s)\]}"'])++""",  # NOSONAR - splitting key/value loses backtracking across (?::?=>?|:) and narrows masking  # noqa: E501
    re.IGNORECASE,
)
_IDENTIFIED_BY = re.compile(r"(identified\W++by\b).*", re.IGNORECASE | re.DOTALL)


def _decimal(value: object) -> Decimal | None:
    """The finite, not negative number ``value`` states, or None."""
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number.adjusted() > _MAX_DIGITS:
        return None
    return number


def counter(value: object) -> str | None:
    """A whole number as an exact decimal string, else None: never a rounded one."""
    if isinstance(value, float) and value >= _EXACT_FLOAT:
        return None
    number = _decimal(value)
    if number is None or number != number.to_integral_value():
        return None
    return str(int(number))


def limit_or_counter(value: object) -> str | None:
    if isinstance(value, str) and value.strip().upper() == "UNLIMITED":
        return "UNLIMITED"
    return counter(value)


def integer(value: object) -> int | None:
    """A whole number of at most 63 bits, else None."""
    exact = counter(value)
    return int(exact) if exact is not None and int(exact) < 2**63 else None


def number(value: object) -> float | None:
    exact = _decimal(value)
    return None if exact is None else float(exact)


def micros_to_millis(micros: object, timed: bool) -> float | None:
    """None when the server did not time it: a zero there was not measured."""
    exact = counter(micros) if timed else None
    return None if exact is None else int(exact) / 1000


def ratio(numerator: object, denominator: object, scale: int) -> float | None:
    """The quotient rounded half up to ``scale`` places."""
    top, bottom = counter(numerator), counter(denominator)
    if top is None or bottom is None or int(bottom) == 0:
        return None
    unit = 10**scale
    return (2 * int(top) * unit + int(bottom)) // (2 * int(bottom)) / unit


def multiply_exact(left: object, right: object) -> str | None:
    a, b = counter(left), counter(right)
    return None if a is None or b is None else str(int(a) * int(b))


def _hide_login(value: str) -> str:
    """Hide from the first word with a ``/`` up to the last ``@``: ``user/password@host``, the form python-oracledb and
    SQL*Plus take, where a password can hold spaces, quotes, ``/`` and ``@``. What else stands between is hidden too.

    ``user/password`` without an ``@`` is shown: nothing tells it from a path."""
    at = value.rfind("@")
    slash = value.find("/", 0, max(at, 0))
    if slash < 0:
        return value
    before = value[:slash]
    if not before:
        start = 0
    elif before[-1].isspace():
        start = slash
    else:
        start = slash - len(before.rsplit(None, 1)[-1])
    if '"' in before:  # a quoted name can hold spaces
        start = min(start, before.index('"'))
    scheme = _SCHEME.match(value, start)
    quoted = value.count('"', at) % 2  # that "@" stands in a quoted password, and no host follows it
    return f"{value[: scheme.end() if scheme else start]}{MASK}{value[value.rindex('"') + 1 if quoted else at :]}"


def _redact(value: str) -> str:
    """Hide credentials of a connection string, under every exposure (BootUI's ``CredentialRedaction``), and the value
    of a password: a quoted one to its last quote, another to the next space or closing bracket. ``IDENTIFIED BY`` hides
    the rest of the text, where a second password can stand."""
    shown = _USER_PARAMETER.sub(rf"\1{MASK}", mask_shown(value))
    return _hide_login(_IDENTIFIED_BY.sub(rf"\1 {MASK}", _PASSWORD.sub(rf"\1{MASK}", shown)))


def _whole(value: object, masker: Masker) -> str | None:
    """A name or a description, masked, on one line."""
    if value is None:
        return None
    raw = str(value)
    if masker.holds_never_shown(raw):
        return MASK
    return _CONTROL.sub(" ", masker.mask_name(_redact(raw))).strip() or None


def _cut(safe: str) -> str:
    return safe if len(safe) <= _MAX_TEXT else f"{safe[: _MAX_TEXT - 1]}…"


def text(value: object, masker: Masker) -> str | None:
    """A name or a description, masked, on one line, at most 400 characters. The cut comes last: a secret that is cut
    in two is not recognised any more."""
    safe = _whole(value, masker)
    return None if safe is None else _cut(safe)


def exposed(key: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    """A value under the exposure policy; ``METADATA_ONLY`` shows that there is one."""
    if value is None:
        return None
    if exposure is Exposure.METADATA_ONLY:
        return MASK
    safe = text(value, masker)
    return None if safe is None else str(masker.mask(key, safe)[0])


def withheld(column: str, value: object, exposure: Exposure) -> bool:
    """Whether a client's name is hidden whole, because the server may have cut it: a secret is known only with its end.
    ``FULL`` hides the password of a URL too, and a ``machine`` is the name of a host unless a sign of an address stands
    in it."""
    if value is None or column not in _KEPT or exposure is Exposure.METADATA_ONLY:
        return False
    said, kept = str(value), _KEPT[column]
    size = len(said.encode("utf-8", "replace"))
    if size <= kept[-1] - 4 and not any(limit - 4 < size <= limit for limit in kept):
        return False
    if exposure is Exposure.FULL:
        return "://" in said
    return column != "machine" or "/" in said or ":" in said


def client_exposed(key: str, value: object, masker: Masker, exposure: Exposure, *, program: bool = False) -> str | None:
    """``exposed`` for what a client says of itself. ``MASKED`` hides every digit, because a user's number stands there
    with or without a sign before it, and the folders of a ``program``. The masker goes first: it knows a secret only
    whole, and what follows the last ``/`` can be a password."""
    if exposure is not Exposure.MASKED:
        return exposed(key, value, masker, exposure)
    safe = _whole(value, masker)
    if safe is None:
        return None
    safe = str(masker.mask(key, safe)[0])
    if program and (end := max(safe.rfind("/"), safe.rfind("\\")) + 1):
        safe = safe[end:] or MASK
    return _cut(_DIGITS.sub(MASK, safe))


def optional_exposed(key: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    """``client_exposed``, but nothing at all under ``METADATA_ONLY``."""
    return None if exposure is Exposure.METADATA_ONLY else client_exposed(key, value, masker, exposure)


def setting_value(name: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    """A server setting; one that holds a path or an address is hidden unless the exposure is ``FULL``."""
    if value is not None and exposure is not Exposure.FULL and any(sign in str(value) for sign in "/\\@"):
        return MASK
    return exposed(f"oracle.parameter.{name}", value, masker, exposure)
