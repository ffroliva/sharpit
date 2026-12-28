"""Shared per-request ORM session totals for the ORM insight kinds (BootUI ``OrmAutoFlush.Totals``).

Lives in the insights package rather than under ``kinds/``, so no kind module imports another. Missing or incomplete
timings stay ``None`` (never turned into zero), and weak-identity-map entity counts stay marked as lower bounds.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sharpit.engine.collectors.insights.requests import Request, count
from sharpit.engine.collectors.insights.snapshot import Snapshot

NO_ORM_SESSIONS = "No ORM session was recorded: this check applies only to requests that use SQLAlchemy ORM sessions."


def no_orm_sessions(snapshot: Snapshot) -> str | None:
    """Why an ORM-session kind does not apply when no ORM session was recorded and nothing could have hidden one."""
    if (
        not snapshot.records.get("orm")
        and snapshot.dropped("orm") == 0
        and int(snapshot.status.get("evictedEvents", 0)) == 0
        and snapshot.unsampled == 0
        and not snapshot.http_suspended
    ):
        return NO_ORM_SESSIONS
    return None


def _non_neg(event: Mapping[str, object], key: str) -> int | None:
    """Non-negative int for ``key`` when present, 0 when absent, or ``None`` when explicitly null or negative."""
    if key not in event:
        return 0
    value = count(event.get(key))
    return value if value is not None and value >= 0 else None


def _add(current: int | None, delta: int | None) -> int | None:
    return None if current is None or delta is None else current + delta


@dataclass(frozen=True, slots=True)
class OrmTotals:
    """One request's ORM session work, summed across all sessions of the request."""

    request_id: str
    auto_flushes: int | None
    auto_flush_nanos: int | None
    flush_nanos: int | None
    unknown_flushes: int
    unknown_flush_nanos: int | None
    statement_nanos: int | None
    entities: int | None
    entities_lower_bound: bool
    incomplete: bool

    @property
    def total_flush_nanos(self) -> int | None:
        """Full, auto, and unknown-origin flush time together, or ``None`` when any part is unknown."""
        if (
            self.incomplete
            or self.flush_nanos is None
            or self.auto_flush_nanos is None
            or self.unknown_flush_nanos is None
        ):
            return None
        return self.flush_nanos + self.auto_flush_nanos + self.unknown_flush_nanos

    @property
    def orm_nanos(self) -> int | None:
        """Total flush time plus session statement time, or ``None`` when any part is unknown."""
        flushes = self.total_flush_nanos
        return None if flushes is None or self.statement_nanos is None else flushes + self.statement_nanos

    def entity_cell(self) -> str:
        """Table cell for peak entity count: ``unknown`` when unmeasured, ``at least N`` for a lower bound."""
        if self.entities is None:
            return "unknown"
        return f"at least {self.entities}" if self.entities_lower_bound else str(self.entities)

    @classmethod
    def of(cls, request: Request) -> OrmTotals | None:
        """Sum all ``orm`` events of ``request``, or ``None`` when the request recorded no ORM session."""
        events = request.children.get("orm", ())
        if not events:
            return None
        incomplete = False
        auto_flushes: int | None = 0
        auto_flush_nanos: int | None = 0
        flush_nanos: int | None = 0
        unknown_flushes = 0
        unknown_flush_nanos: int | None = 0
        statement_nanos: int | None = 0
        entities: int | None = None
        lower_bound = False
        for event in events:
            if event.get("statementsIncomplete") is True:
                incomplete = True
            auto_flushes = _add(auto_flushes, _non_neg(event, "partialFlushes"))
            auto_flush_nanos = _add(auto_flush_nanos, _non_neg(event, "partialFlushNanos"))
            flush_nanos = _add(flush_nanos, _non_neg(event, "flushNanos"))
            unknown_flush_nanos = _add(unknown_flush_nanos, _non_neg(event, "unknownFlushNanos"))
            statement_nanos = _add(statement_nanos, _non_neg(event, "statementNanos"))
            if (unknown := _non_neg(event, "unknownFlushes")) is None:
                incomplete = True
            else:
                unknown_flushes += unknown
            ent = count(event.get("entitiesInContext"))
            if ent is not None and ent >= 0:
                entities = ent if entities is None else max(entities, ent)
                lower_bound = lower_bound or event.get("entitiesLowerBound") is True
        return cls(
            request_id=request.request_id,
            auto_flushes=None if incomplete else auto_flushes,
            auto_flush_nanos=None if incomplete else auto_flush_nanos,
            flush_nanos=None if incomplete else flush_nanos,
            unknown_flushes=unknown_flushes,
            unknown_flush_nanos=None if incomplete else unknown_flush_nanos,
            statement_nanos=None if incomplete else statement_nanos,
            entities=entities,
            entities_lower_bound=lower_bound,
            incomplete=incomplete,
        )
