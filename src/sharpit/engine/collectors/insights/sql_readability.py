"""Shared tests for deciding whether journal SQL can be read as a statement."""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass

from sharpit.engine.collectors.insights.text import stable_hash
from sharpit.engine.sqltext import MASK, UNSUPPORTED_STATEMENT, is_select_fingerprint

UNREADABLE = frozenset({MASK, UNSUPPORTED_STATEMENT})
SET_OPERATION = re.compile(r"\b(union|intersect|except)\b", re.IGNORECASE)
# a quoted table name is masked to "?" in the journal, after its schema if that is not quoted
MASKED_NAME = r"(?:[\w$]+\s*\.\s*)*\?"
MASKED_READ = re.compile(rf"\b(?:from|join)\s+{MASKED_NAME}", re.IGNORECASE)
WRITE = re.compile(r"\s*(insert|update|delete|merge|replace)\b", re.IGNORECASE)
# a report reads every journaled text in the same order, so a cache smaller than the texts it reads never hits;
# an entry keeps its text, at most 20,000 characters, after the event is evicted
CACHED_TEXTS = 8_192


@dataclass(frozen=True, slots=True)
class SqlStatement:
    text: str
    fingerprint: str
    unreadable_or_compound: bool
    is_select: bool
    is_write: bool
    dml_verb: str | None
    readable: bool

    @property
    def normalized(self) -> str:
        """Built on each use: kept, it would be a second copy of every cached text."""
        return " ".join(self.text.split())


def readable(text: object) -> bool:
    return isinstance(text, str) and bool(text.strip()) and text not in UNREADABLE


def _strip_leading_comments(statement: str) -> str:
    i, length = 0, len(statement)
    while i < length:
        if statement[i].isspace():
            i += 1
        elif statement.startswith("--", i):
            newline = statement.find("\n", i + 2)
            i = length if newline < 0 else newline + 1
        elif statement.startswith("/*", i):
            end = statement.find("*/", i + 2)
            i = length if end < 0 else end + 2
        else:
            break
    return statement[i:]


@functools.lru_cache(maxsize=CACHED_TEXTS)
def read_statement(statement: str) -> SqlStatement:
    """Parse and classify a SQL statement string once, cached across kinds."""
    is_read = bool(statement.strip()) and statement not in UNREADABLE
    is_unreadable = not is_read or statement.endswith("…") or SET_OPERATION.search(statement) is not None
    fp = stable_hash(" ".join(statement.split()))
    stripped = _strip_leading_comments(statement)
    is_sel = is_select_fingerprint(stripped)
    write_match = WRITE.match(stripped)
    is_write = write_match is not None and not is_sel
    verb = write_match.group(1).lower() if write_match else None
    return SqlStatement(
        text=statement,
        fingerprint=fp,
        unreadable_or_compound=is_unreadable,
        is_select=is_sel,
        is_write=is_write,
        dml_verb=verb,
        readable=is_read,
    )


def is_unreadable_or_compound(statement: str) -> bool:
    """Whether statement is unreadable, truncated, or contains set operations."""
    return read_statement(statement).unreadable_or_compound


def event_duration(event: dict[str, object]) -> int:
    """The event's duration in nanoseconds, or -1 when missing or negative."""
    duration = event.get("durationNanos")
    return duration if isinstance(duration, int) and duration >= 0 else -1


def event_call_site(event: dict[str, object]) -> str:
    """The event's call site string, or empty string when missing or non-string."""
    site = event.get("callSite")
    return site if isinstance(site, str) else ""


def event_start(event: dict[str, object]) -> int:
    """Monotonic start in nanoseconds (completedNanos - durationNanos), or 2**63 - 1 when unknown."""
    completed = event.get("completedNanos")
    duration = event.get("durationNanos")
    if isinstance(completed, int) and isinstance(duration, int) and completed >= 0 and duration >= 0:
        return completed - duration
    return 2**63 - 1
