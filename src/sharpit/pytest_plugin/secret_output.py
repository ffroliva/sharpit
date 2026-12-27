"""Declared made-up secrets (``sharpit_canaries``) and the search for them in the output pytest captured of a test."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

INI = "sharpit_canaries"
MIN_LENGTH = 12  # a shorter value would match ordinary output by accident


def parse_canaries(lines: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """``label=value`` lines. An error names the line only: a secret that holds "=" can end up in the label."""
    found: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        label, _, value = (part.strip() for part in line.partition("="))
        if not label or not value:
            raise ValueError(f"{INI}: line {number} is not label=value")
        if len(value) < MIN_LENGTH:
            raise ValueError(f"{INI}: the value on line {number} needs at least {MIN_LENGTH} characters")
        if value[0] in "\"'" or re.search(r"\s[#;]", value):
            raise ValueError(f"{INI}: line {number} has a quote or a comment, which would count as part of the value")
        if label in found:
            raise ValueError(f"{INI}: the label on line {number} is declared twice")
        found[label] = value
    return tuple(found.items())


def leaks(report: Any, canaries: tuple[tuple[str, str], ...], start: int = 0) -> list[tuple[str, str]]:
    """``(label, sink)`` of each declared value in the captured output, which includes the setup's; never the value.

    A rerun's report repeats the sections of the attempts before it: ``start`` skips them."""
    # pytest names a section "Captured <stdout|stderr|log> <phase>"
    return sorted(
        {
            (label, name.split()[1])
            for name, text in report.sections[start:]
            if name.startswith("Captured ")
            for label, value in canaries
            if value in text
        }
    )
