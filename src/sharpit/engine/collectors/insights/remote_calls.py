"""The outbound HTTP and AI calls of a request as the kinds read them: a name without a masked part, and a span."""

from __future__ import annotations

from collections.abc import Mapping

from sharpit.engine.capture import outbound
from sharpit.engine.collectors.insights.requests import count, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.sqltext import MASK

Span = tuple[int, int]


def outbound_complete(snapshot: Snapshot) -> bool:
    """``outboundComplete``: every outbound call was recorded, so a request without one made none."""
    if not snapshot.available(outbound.SOURCE) or snapshot.dropped(outbound.SOURCE):
        return False
    return not snapshot.journaled("ai") or (snapshot.available("ai") and snapshot.dropped("ai") == 0)


def completed_span(event: Mapping[str, object]) -> Span | None:
    """When the work of ``event`` ran on the monotonic clock, or ``None`` without a completion or a duration."""
    completed, took = count(event.get("completedNanos")), count(event.get("durationNanos"))
    if completed is None or completed < 0 or took is None or took < 0:
        return None
    return completed - took, completed


def _shown(value: object) -> str:
    """``value`` when it can stand in a sentence: a mask inside one would hide everything after it."""
    text = text_or_none(value) or ""
    return "" if MASK in text else text


def rest_label(event: Mapping[str, object]) -> str:
    """``describe(RestClientPayload)``: ``GET stock:8080/items``, the path as its shape."""
    method, address = _shown(event.get("method")), _shown(event.get("host")) + _shown(event.get("path"))
    return f"{method} {address}".strip() or "HTTP call"


def ai_label(event: Mapping[str, object]) -> str:
    """``describe(AiPayload)``: ``AI chat (gpt-4o)``."""
    operation, model = _shown(event.get("operation")), _shown(event.get("model"))
    label = f"AI {operation}" if operation else "AI call"
    return f"{label} ({model})" if model else label
