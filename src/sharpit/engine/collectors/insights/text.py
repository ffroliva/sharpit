"""Sentence helpers for insight text. Callers pass journal fields only: masked and literal-free at offer."""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Sequence

from sharpit.engine.capture.journal import display_shape
from sharpit.engine.sqltext import MASK

_FNV_BASIS, _FNV_PRIME, _MASK64 = 0xCBF29CE484222325, 0x100000001B3, (1 << 64) - 1


@functools.lru_cache(maxsize=1024)
def stable_hash(value: str | None) -> str:
    """``InsightText.stableHash``: FNV-1a over UTF-16 code units, the first ten hex digits."""
    code = _FNV_BASIS
    data = (value or "").encode("utf-16-le")
    for u16 in memoryview(data).cast("H"):
        code = ((code ^ u16) * _FNV_PRIME) & _MASK64
    return f"{code:016x}"[:10]


def counted(count: int, noun: str, plural: str | None = None) -> str:
    """``InsightText.counted``: ``1 request``, ``3 requests``."""
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


def simple_name(name: object) -> str:
    """``InsightText.simpleName``: the part after the last dot, ``?`` for none."""
    return name.rsplit(".", 1)[-1] if isinstance(name, str) and name.strip() else "?"


MAX_QUOTED = 80  # InsightText.MAX_QUOTED_SQL: the longest text quoted in a sentence


def quoted(text: str | None) -> str:
    """``InsightText.quoted``: whitespace flattened, cut to 80 characters with an ellipsis."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= MAX_QUOTED else flat[: MAX_QUOTED - 1] + "…"


def statement_text(sql: str | None) -> str:
    """``InsightText.statement``: literal-free display shape, quoted to 80 characters."""
    return quoted(display_shape(sql or ""))


def statement_ref(sql: str | None) -> str:
    """``statement_text`` in backticks, or neutral words: a mask inside a sentence would hide everything after it."""
    shape = display_shape(sql or "")
    return "a statement with a masked value" if MASK in shape else f"`{quoted(shape)}`"


# repeated-selects' default floor (RepeatedSelects.java:44-61); the kind's lane shares these literals, not a copy
MIN_REQUESTS, HIGH_REPEAT_KEEP = 3, 10
UNDER_DEFAULT_FLOOR = (
    f"Repeated SELECTs under 50 ms of summed measured time, seen in fewer than {MIN_REQUESTS} requests and fewer than "
    f"{HIGH_REPEAT_KEEP} times in any one, are left out of the default agent list; "
    "ask for them with the query repeated-selects."
)


def unit(route: str | None) -> str:
    """``InsightText.unit``: what one unit of a route's work is called (sharpit's routes are all requests)."""
    del route  # BootUI's "@Scheduled " and "consume " routes come from Java producers no sharpit producer has
    return "request"


def millis(nanos: int) -> str:
    """``InsightText.millis``: milliseconds, one decimal below 10 ms."""
    ms = nanos / 1_000_000
    return f"{ms:.1f}" if ms < 10 else str(int(ms + 0.5))


def median(values: list[int]) -> int:
    """``RouteTimeBreakdown.median``: the lower median, 0 for none."""
    return sorted(values)[(len(values) - 1) // 2] if values else 0


def primary_call_site(sites: Sequence[str]) -> str:
    """The most frequent call site among the executions, preserving first-seen order on ties."""
    # Counter keeps first-seen order and most_common sorts stably, so ties go to the site seen first, in one pass
    return Counter(sites).most_common(1)[0][0] if sites else ""


# The anonymous-access kinds (BootUI decides them from its authorization layer).
ANONYMOUS_ACCESS_NOT_APPLICABLE = (
    "sharpit observes no authorization decision: FastAPI security dependencies decide inside the endpoint, "
    "and a request without a recorded principal may still be authenticated by a middleware or a dependency, "
    "so anonymous access cannot be proven without running application code. The Security Advisor covers part "
    "of this statically: SEC-AUTHZ-002 when no route is secured, SEC-AUTHZ-001 for an unsecured "
    "state-changing route in an otherwise secured app."
)


def checkouts_left_out(requests: int) -> str:
    return (
        f"Request sampling left out {counted(requests, 'request')}, whose routine checkouts are not in these figures."
    )


# the warning beside the advice to clear a session, the same in each kind that gives it
EXPUNGE_ALL_LOSES = (
    "Flush first: `expunge_all()` drops changes that are not flushed, and a later change to an object it detached is "
    "not saved."
)
