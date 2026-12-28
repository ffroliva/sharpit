"""What leaves the console: ``masking.more`` on every text of a finished answer, after every rule and every decision.

Each function here is the last step of an output. Its result is written or sent, and no rule reads it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Any, cast

from sharpit.engine.masking import KEY_SIGNS, Masker, more

NOTHING: frozenset[str] = frozenset()
# the field of a tool's answer that names a logger: the name as it is sets the level of the logger
LOGGER_FIELD = {"get_loggers": frozenset({"name"}), "get_log_tail": frozenset({"logger"})}
_HINTS = tuple(sign.encode() for sign in KEY_SIGNS)  # a body is searched for them faster than it is parsed


def _hidden(value: Any, keep: AbstractSet[str]) -> Any:
    if isinstance(value, str):
        return more(value)
    if isinstance(value, Mapping):
        shown: dict[Any, Any] = {}
        for key, item in cast("Mapping[Any, Any]", value).items():
            name = _hidden(key, keep)
            while name in shown:  # two names that look alike now: both rows stay
                name += " "
            shown[name] = item if key in keep else _hidden(item, keep)
        return shown
    if isinstance(value, list | tuple):
        return [_hidden(item, keep) for item in cast("list[Any]", value)]
    return value


def outgoing(value: Any, masker: Masker, keep: AbstractSet[str] = NOTHING) -> Any:
    """A copy of ``value`` with ``more`` on every text in it, except in the fields named in ``keep``."""
    return _hidden(value, keep) if masker.hides_secrets else value


def outgoing_json(body: bytes, masker: Masker, keep: AbstractSet[str] = NOTHING) -> bytes:
    """``outgoing`` for a rendered JSON body, which is parsed only when it holds a hint."""
    if not masker.hides_secrets or not any(hint in body for hint in _HINTS):
        return body
    shown = _hidden(json.loads(body), keep)
    return json.dumps(shown, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
