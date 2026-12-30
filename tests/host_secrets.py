"""The secret shapes of the masking corpora that a host name can hold: letters, digits, ``-``, ``_`` and ``.`` only.

Built when imported. A test names a shape by its key, so a failure never prints its value.
"""

from __future__ import annotations

import secrets
import string

from tests.engine.test_masking import VENDOR_PREFIXES

_CAPITALS = string.ascii_uppercase + string.digits


def _capitals(length: int) -> str:
    return "".join(secrets.choice(_CAPITALS) for _ in range(length))


def _segment(start: str) -> str:
    return f"{start}Ab{secrets.token_hex(8)}"


HOST_SECRETS: dict[str, str] = {
    **{prefix: prefix + _segment("") for prefix in VENDOR_PREFIXES},
    **{prefix: prefix + _capitals(16) for prefix in ("AKIA", "ASIA")},
    "JWT": ".".join((_segment("eyJ"), _segment("eyJ"), _segment("s"))),  # spans three labels
}
# recognized by a mix of capitals and small letters: nothing tells them from an ordinary host once it is in lower case
CASE_BOUND = frozenset({"AIza", "JWT"})
PLACES = {"first label": "{}.up.test", "inner label": "eu.{}.up.test", "whole host": "{}"}
