"""Shared bounds, cooperative read budget and report helpers for database runtime panels."""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

STATEMENT_TIMEOUT = 5.0
LOCK_TIMEOUT = 2.0
READ_BUDGET = 15.0
MAX_ROW_LIMIT = 2_147_483_646
# the wall timeout outlasts the cooperative budget by one statement plus this margin, so the budget's own SKIPPED path
# is what normally stops a slow read; the wall timeout is only the backstop
WALL_MARGIN = 1.0

UNREAD = "The read budget ran out before this datasource was read."
BUDGET_RAN_OUT = "The read budget ran out while reading this datasource."
BUDGET_SKIPPED = "The read budget ran out before this section was read."


class ReadBudget:
    """One cooperative wall-clock deadline, checked between queries and rows without interrupting a call."""

    def __init__(self, deadline: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.deadline = deadline
        self._clock = clock

    @classmethod
    def start(cls, seconds: float, clock: Callable[[], float] = time.monotonic) -> ReadBudget:
        return cls(clock() + seconds, clock)

    def remaining(self) -> float:
        return max(0.0, self.deadline - self._clock())

    def exhausted(self) -> bool:
        return self._clock() >= self.deadline


def validate_limit(value: int, name: str) -> int:
    if isinstance(value, bool) or value < 1:
        raise ValueError(f"{name} must be >= 1")
    if value > MAX_ROW_LIMIT:
        raise ValueError(f"{name} must be <= {MAX_ROW_LIMIT}")
    return value


def read_one_past[T](rows: Sequence[T], limit: int) -> tuple[list[T], bool]:
    if len(rows) > limit:
        return list(rows[:limit]), True
    return list(rows), False


def has_async_engine(ctx: SharpitContext, dialects: Collection[str]) -> bool:
    """Whether a registered engine matching one of ``dialects`` is async."""
    registry = ctx.capture.engine_registry
    for _name, engine in registry.engines() if registry is not None else []:
        dialect = getattr(engine, "dialect", None)
        if getattr(dialect, "name", None) in dialects and getattr(dialect, "is_async", False):
            return True
    return False


def diagnostic(source: str, level: str, message: str | None) -> dict[str, Any]:
    return {"source": source, "level": level, "message": message}


def section_diagnostics(name: str, sections: Sequence[Mapping[str, Any]], diagnostics: list[dict[str, Any]]) -> None:
    for section in sections:
        source = f"{name}/{section['id']}"
        if section["status"] != "AVAILABLE":
            level = "ERROR" if section["status"] == "FAILED" else "WARNING"
            diagnostics.append(diagnostic(source, level, section["reason"]))
        elif section.get("reason") is not None:
            diagnostics.append(diagnostic(source, "INFO", section["reason"]))


def datasource_status(sections: Sequence[Mapping[str, Any]], truncated: bool) -> str:
    if not any(s["status"] == "AVAILABLE" for s in sections):
        return "ERROR"
    complete = all(s["status"] == "AVAILABLE" and s.get("reason") is None for s in sections)
    return "READ" if complete and not truncated else "PARTIAL"


def overall_status(
    items: Sequence[Mapping[str, Any]], unread: Sequence[str], truncated: bool, product: str
) -> tuple[str, str | None]:
    statuses = [item["status"] for item in items]
    if all(status == "ERROR" for status in statuses):
        return "ERROR", f"No {product} datasource could be read."
    if unread or truncated or any(status in {"ERROR", "PARTIAL"} for status in statuses):
        message = (
            "The read budget ran out before every datasource was read; see the diagnostics."
            if unread
            else "Some results are incomplete; see the section details and diagnostics."
        )
        return "PARTIAL", message
    return "READ", None


def summary_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": item["name"],
            "status": item["status"],
            "message": item["message"],
            "truncated": item["truncated"],
            "sections": [
                {k: section[k] for k in ("id", "status", "reason", "rowCount", "truncated")}
                for section in item.get("sections", [])
            ],
        }
        for item in items
    ]
