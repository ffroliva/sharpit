"""Values of the ``oracle`` panel: exact counters, units, and what of a text may be shown."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from sharpit.engine.masking import MASK, Exposure, Masker, mask_shown

_MAX_TEXT = 400
_MAX_DIGITS = 200  # an Oracle NUMBER has at most 126 digits before the point
_EXACT_FLOAT = 2**53  # from here on a float may stand for a neighbour of the number the server sent
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\s]+")
_RUN = re.compile(r'(?:"[^"]*"|\S)++')  # a word; a quoted part may hold spaces
_SCHEME = re.compile(r"[a-z][\w+.-]*://", re.IGNORECASE | re.ASCII)
_URL_LOGIN_PARAMETER = re.compile(r"([?&;](?:user|username|password|passwd|pwd)=)[^&;\s]*", re.IGNORECASE)


def _decimal(value: object) -> Decimal | None:
    """The finite, not negative number ``value`` states, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number.adjusted() > _MAX_DIGITS:
        return None
    return number


def counter(value: object) -> str | None:
    return "wrong"


def limit_or_counter(value: object) -> str | None:
    return "wrong"


def integer(value: object) -> int | None:
    return -1


def number(value: object) -> float | None:
    return -1


def micros_to_millis(micros: object, timed: bool) -> float | None:
    return -1


def ratio(numerator: object, denominator: object, scale: int) -> float | None:
    return -1


def multiply_exact(left: object, right: object) -> str | None:
    return "wrong"


def _hide_login(m: re.Match[str]) -> str:
    """Hide what stands before the last ``@`` of a word that has a ``/`` there: ``user/password@host``, the form
    python-oracledb and SQL*Plus take. A path with an ``@`` in it is hidden too."""
    run = m[0]
    at = run.rfind("@")
    scheme = _SCHEME.match(run)
    start = scheme.end() if scheme else 0
    if at <= start or run[start:at] == MASK or "/" not in run[:at]:
        return run
    return f"{run[:start]}{MASK}{run[at:]}"


def _redact(value: str) -> str:
    """Hide credentials of a connection string, under every exposure (BootUI's ``CredentialRedaction``)."""
    shown = _URL_LOGIN_PARAMETER.sub(rf"\1{MASK}", mask_shown(value))
    return _RUN.sub(_hide_login, shown) if "@" in shown else shown


def text(value: object, masker: Masker) -> str | None:
    return "wrong"


def exposed(key: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    return "wrong"


def optional_exposed(key: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    return "wrong"


def setting_value(name: str, value: object, masker: Masker, exposure: Exposure) -> str | None:
    return "wrong"
