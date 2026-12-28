"""Taking declared made-up secrets out of everything a test session writes or sends: one function, no field list."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, cast

from sharpit.engine.masking import MASK

WINDOW = 8  # a run of this many characters of a value counts as the value (as in scripts/dev/masking_gate.py)
# one character as percent-encoding, JSON or ``repr`` can write it; bounded, so a run of backslashes stays linear
_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}|\\{1,4}(?:u00|x)[0-9A-Fa-f]{2}|\\{1,4}/")
# case is folded because header names are reported in lower case and methods in upper case; "+" is an encoded space
_FOLD = {**{code: code + 32 for code in range(ord("A"), ord("Z") + 1)}, ord("+"): " "}


def _decoded(text: str) -> tuple[str, list[int]]:
    """``text`` with each escape as its character, and where each character starts in ``text`` (then the end)."""
    parts: list[str] = []
    starts: list[int] = []
    at = 0
    for escape in _ESCAPE.finditer(text):
        starts += range(at, escape.start() + 1)
        parts += (text[at : escape.start()], "/" if escape[0][-1] == "/" else chr(int(escape[0][-2:], 16)))
        at = escape.end()
    starts += range(at, len(text) + 1)
    return "".join([*parts, text[at:]]), starts


class Redactor:
    """Replaces each value, and each run of ``WINDOW`` characters of one, in every string of a nested structure.

    ``own_text`` is what sharpit itself writes and reads back (keys, rule ids, labels): a run found in it is no part
    of a secret and stays, unless it stands in the whole value.
    """

    def __init__(self, values: Iterable[str], own_text: str = "") -> None:
        folded, own = [value.translate(_FOLD) for value in values], own_text.translate(_FOLD)
        runs = {value[i : i + WINDOW] for value in folded for i in range(len(value) - WINDOW + 1)}
        self._runs = frozenset(run for run in runs if run not in own)
        self._whole = re.compile("|".join(re.escape(value) for value in sorted(folded, key=len, reverse=True)))

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, (list, tuple)):
            items = [self(item) for item in cast("Sequence[Any]", value)]
            return items if isinstance(value, list) else tuple(items)
        if not isinstance(value, dict):
            return value
        shown: dict[Any, Any] = {}
        for key, item in cast("dict[Any, Any]", value).items():
            name = self(key)
            while name in shown:  # two keys that mask alike stay two
                name += "*"
            shown[name] = self(item)
        return shown

    def _spans(self, text: str, starts: Sequence[int]) -> list[tuple[int, int]]:
        text = text.translate(_FOLD)
        runs = self._runs
        found = [(starts[i], starts[i + WINDOW]) for i in range(len(text) - WINDOW + 1) if text[i : i + WINDOW] in runs]
        return found + [(starts[whole.start()], starts[whole.end()]) for whole in self._whole.finditer(text)]

    def _text(self, text: str) -> str:
        spans = self._spans(text, range(len(text) + 1))
        if _ESCAPE.search(text):
            spans += self._spans(*_decoded(text))
        parts: list[str] = []
        end = 0
        for start, stop in sorted(spans):
            if start > end or not parts:
                parts += (text[end:start], MASK)
            end = max(end, stop)
        return "".join([*parts, text[end:]])
