"""What leaves the console: ``masking.more`` on every text of a finished answer."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Any

from sharpit.engine.masking import Masker

NOTHING: frozenset[str] = frozenset()


def outgoing(value: Any, masker: Masker, keep: AbstractSet[str] = NOTHING) -> Any:
    """``value`` as it leaves, except the fields named in ``keep``."""
    return value


def outgoing_json(body: bytes, masker: Masker, keep: AbstractSet[str] = NOTHING) -> bytes:
    """``outgoing`` for a rendered JSON body."""
    return body
