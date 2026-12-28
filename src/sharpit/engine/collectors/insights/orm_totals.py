"""Shared per-request ORM session totals for the ORM insight kinds (BootUI ``OrmAutoFlush.Totals``).

Lives in the insights package rather than under ``kinds/``, so no kind module imports another. What an event does not
carry is unknown: it stays ``None``, never zero. Weak-identity-map entity counts stay marked as lower bounds.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sharpit.engine.collectors.insights.requests import count, events_by_request
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted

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


def left_uncounted(requests: int, noun: str, had: str) -> str:
    """The note on requests that a kind could not judge, for what their records ``had``."""
    return f"{counted(requests, noun)} had {had} and {'is' if requests == 1 else 'are'} not counted."


def known(event: Mapping[str, object], key: str) -> int | None:
    """The non-negative number of ``key``; ``None``, unknown, when it is absent, null or negative."""
    value = count(event.get(key))
    return value if value is not None and value >= 0 else None


def _total(events: Sequence[Mapping[str, object]], key: str) -> int | None:
    total = 0
    for event in events:
        if (value := known(event, key)) is None:
            return None
        total += value
    return total


def _wrote(events: Sequence[Mapping[str, object]]) -> bool | None:
    answers = [event.get("wrote") for event in events]
    if True in answers:
        return True
    return False if all(answer is False for answer in answers) else None


@dataclass(frozen=True, slots=True)
class OrmTotals:
    """One request's ORM session work, summed across all sessions of the request; ``None`` is unknown."""

    request_id: str
    auto_flushes: int | None
    auto_flush_nanos: int | None
    flush_nanos: int | None
    unknown_flushes: int | None
    unknown_flush_nanos: int | None
    statements: int | None
    statement_nanos: int | None
    dirty: int | None
    wrote: bool | None  # ``None``: a statement ran whose effect the session does not know
    entities: int | None
    entities_lower_bound: bool
    unsized_sessions: int  # those that never flushed or committed, so nothing measured their entities

    @property
    def total_flush_nanos(self) -> int | None:
        """Full, auto, and unknown-origin flush time together, or ``None`` when any part is unknown."""
        if self.flush_nanos is None or self.auto_flush_nanos is None or self.unknown_flush_nanos is None:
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
    def of(cls, request_id: str, events: Sequence[Mapping[str, object]]) -> OrmTotals:
        """The sum of one request's ``orm`` events. Those with incomplete statements carry null where it matters."""
        sizes = [(size, event) for event in events if (size := known(event, "entitiesInContext")) is not None]
        return cls(
            request_id=request_id,
            auto_flushes=_total(events, "partialFlushes"),
            auto_flush_nanos=_total(events, "partialFlushNanos"),
            flush_nanos=_total(events, "flushNanos"),
            unknown_flushes=_total(events, "unknownFlushes"),
            unknown_flush_nanos=_total(events, "unknownFlushNanos"),
            statements=_total(events, "statements"),
            statement_nanos=_total(events, "statementNanos"),
            dirty=_total(events, "dirtyEntities"),
            wrote=_wrote(events),
            entities=max((size for size, _ in sizes), default=None),
            entities_lower_bound=any(event.get("entitiesLowerBound") is not False for _, event in sizes),
            unsized_sessions=len(events) - len(sizes),
        )


def totals_by_request(snapshot: Snapshot) -> dict[str, OrmTotals]:
    """The totals of each request that recorded an ORM session; ``Snapshot.orm_totals`` keeps them for every kind."""
    return {
        request_id: OrmTotals.of(request_id, events)
        for request_id, events in events_by_request(snapshot, "orm").items()
    }
