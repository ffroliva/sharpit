"""Live Activity rows from journal events: one renderer per source, over the masked event and its decision.

Port of BootUI ``JournalActivityFeed.toEntry`` (``JournalActivityFeed.java:446-467`` http, ``:468-487`` sql,
``:521-541`` exception, ``:690-713`` mail, ``:751-765,1028-1052`` ai, ``:844-864`` log, ``:882-898`` the entry). A
renderer reads its type, severity, time, duration and ids from the ``Decision`` (shown values only, D-shown) and its
texts from the masked event; it never sees the raw event. Row ids, parents and the N+1 flag are the feed's.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sharpit.engine.capture.activity_decision import Decision
from sharpit.engine.masking import Masker


@dataclass(frozen=True, slots=True)
class RowContext:
    """What a renderer reads besides the decision and the masked event: the ring stamp, the thresholds and, for an
    EXCEPTION row, the masked ``http`` event of its owner request."""

    stamp: int
    masker: Masker
    request_slow_ms: int = 0
    sql_slow_ms: int = 0
    owner: Mapping[str, object] | None = None


Renderer = Callable[[Decision, Mapping[str, object], RowContext], "dict[str, Any] | None"]


def _stub(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    del decision, shown, context
    return None


RENDERERS: dict[str, Renderer] = dict.fromkeys(("http", "sql", "exception", "log", "mail", "ai"), _stub)


def row_time(decision: Decision, stamp: int) -> int | None:
    """A row's time: the decision's epoch; a ``mail`` or ``ai`` event without one takes the ring stamp (D-stamp)."""
    del decision, stamp
    return None


def base_row(decision: Decision, shown: Mapping[str, object], context: RowContext, **fields: Any) -> dict[str, Any]:
    """The entry fields every renderer shares (time, correlation id, thread) plus ``fields``."""
    del decision, shown, context
    return dict(fields)


def render(
    decision: Decision,
    shown: Mapping[str, object],
    context: RowContext,
    table: Mapping[str, Renderer] = RENDERERS,
) -> dict[str, Any] | None:
    """The row of a decided event, or ``None`` for a source with no renderer or an event it cannot read."""
    renderer = table.get(decision.source)
    return None if renderer is None else renderer(decision, shown, context)
