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

from sharpit.engine.capture.activity_decision import Decision, duration_ms
from sharpit.engine.capture.activity_shape import entry
from sharpit.engine.capture.request_journal.dto import text_or_none
from sharpit.engine.capture.request_journal.timeline import timeline_item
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

_STAMPED = frozenset({"mail", "ai"})  # their producers record no epoch (D-stamp)


def row_time(decision: Decision, stamp: int) -> int | None:
    """A row's time: the decision's epoch; a ``mail`` or ``ai`` event without one takes the ring stamp (D-stamp)."""
    if decision.epoch_millis is not None:
        return decision.epoch_millis
    return stamp if decision.source in _STAMPED else None


def base_row(decision: Decision, shown: Mapping[str, object], context: RowContext, **fields: Any) -> dict[str, Any]:
    """The entry fields every renderer shares (time, correlation id, thread) plus ``fields``
    (``JournalActivityFeed.entry``); the correlation id is the shown trace id (D-corr)."""
    return entry(
        timestamp=row_time(decision, context.stamp),
        correlationId=decision.trace_id,
        thread=text_or_none(shown.get("thread")),
        **fields,
    )


def _slow(ms: int | None, threshold_ms: int) -> bool:
    """``RequestSlowThreshold.isSlow``: a threshold of 0 flags nothing."""
    return threshold_ms > 0 and ms is not None and ms >= threshold_ms


def row_severity(decision: Decision, context: RowContext) -> str:
    """The decision's severity; an OK request or executed statement at its threshold is SLOW, derived at read
    (``JournalActivityFeed.requestSeverity``; the SQL event carries no ``failedOrSlow``, D-sqlslow)."""
    threshold = {"http": context.request_slow_ms, "sql": context.sql_slow_ms}.get(decision.source, 0)
    ms = duration_ms(decision) if decision.executed else None
    return "SLOW" if decision.severity == "OK" and _slow(ms, threshold) else decision.severity


def _request(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    status, duration = decision.status, duration_ms(decision)
    if status is None or duration is None:
        return None
    method, path = text_or_none(shown.get("method")), text_or_none(shown.get("path"))
    template = text_or_none(shown.get("routeTemplate"))
    return base_row(
        decision,
        shown,
        context,
        type=decision.type,
        severity=row_severity(decision, context),
        summary=f"{'' if method is None else method + ' '}{path or ''} → {status}".strip(),
        detail=template if template is not None and template != path else None,  # routeDetail
        durationMs=duration,
        method=method,
        path=path,
        status=status,
        profileable=decision.request_id is not None,
    )


def _timeline(
    decision: Decision, shown: Mapping[str, object], context: RowContext, **fields: Any
) -> dict[str, Any] | None:
    """A row whose summary and detail are the request timeline's label and detail for the masked event."""
    item = timeline_item(shown, 0, context.masker)
    if item is None:
        return None
    return base_row(
        decision,
        shown,
        context,
        type=decision.type,
        severity=row_severity(decision, context),
        summary=item["label"],
        detail=item["detail"],
        **fields,
    )


def _sql(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    return _timeline(decision, shown, context, durationMs=duration_ms(decision) if decision.executed else None)


def _exception(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    owner = context.owner or {}  # as 1.x does, an exception names the request it was raised in
    return _timeline(
        decision,
        shown,
        context,
        exceptionGroupId=decision.group_id,
        method=text_or_none(owner.get("method")),
        path=text_or_none(owner.get("path")),
    )


def _plain(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    return _timeline(decision, shown, context)


def _ai(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
    return _timeline(decision, shown, context, durationMs=duration_ms(decision))


RENDERERS: dict[str, Renderer] = {
    "http": _request,
    "sql": _sql,
    "exception": _exception,
    "log": _plain,
    "mail": _plain,
    "ai": _ai,
}


def readable(decision: Decision, stamp: int) -> bool:
    """Whether the decided event can be rendered: it has a time, and a request has a status and a duration; the feed
    masks only an event that renders."""
    if decision.source not in RENDERERS or row_time(decision, stamp) is None:
        return False
    return decision.source != "http" or (decision.status is not None and duration_ms(decision) is not None)


def render(
    decision: Decision,
    shown: Mapping[str, object],
    context: RowContext,
    table: Mapping[str, Renderer] = RENDERERS,
) -> dict[str, Any] | None:
    """The row of a decided event, or ``None`` for a source with no renderer or an event it cannot read."""
    renderer = table.get(decision.source)
    if renderer is None or row_time(decision, context.stamp) is None:
        return None
    return renderer(decision, shown, context)
