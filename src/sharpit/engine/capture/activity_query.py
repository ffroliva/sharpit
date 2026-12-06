"""Live Activity query parser (port of BootUI ``McpAgentViews.ActivityFilter``)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ActivityFilter:
    """How a ``get_live_activity`` query filters the stream (stub for red-first verification)."""

    type: str | None = None
    severity: str | None = None
    text: str | None = None
    namespace: str | None = None
    application: str | None = None
    run: str | None = None
    instance: str | None = None
    route: str | None = None

    @property
    def instance_id(self) -> str | None:
        return self.instance

    @classmethod
    def of(cls, query: str | None) -> ActivityFilter:
        del query
        return cls(text="__stub__")
