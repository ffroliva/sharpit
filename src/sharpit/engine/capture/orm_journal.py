"""The ``orm`` journal event: what one ORM session did for one request (BootUI ``OrmPayload``, ``OrmSessionEvents``).

Counts and times only: never an entity, a parameter or a statement. ``engine/sqla/session_events.py`` feeds the meter.

Flush times leave out the statements a flush executed, so they sit beside SQL time rather than inside it. A flush that
is the first to need a connection includes the wait for it, as BootUI's does.

Deviations from BootUI:
- ``acquisitionNanos`` and ``persistenceUnit`` are null: SQLAlchemy reports no start of an acquisition, and a session
  has no name. The ``l2*`` keys are absent: SQLAlchemy has no second-level cache.
- ``entitiesInContext`` is null, not -1, when it was never read. The identity map holds its entities weakly, so its
  length is a sample and the peak a lower bound: ``entitiesLowerBound`` says so.
- ``commitFlushes`` (of ``flushes``, those a commit ran) and ``wrote`` have no BootUI counterpart. Nor have
  ``unknownFlushes`` and ``unknownFlushNanos``: flushes whose caller is not recognised, which are in no other count and
  have ``auto`` null in the timeline.
- ``statementsIncomplete``: a statement ran that sharpit cannot charge to one session, the transaction or the request
  began before the listeners, or another ``after_begin`` listener runs before sharpit's. The numbers that rest on the
  statements or on the connection are then null: unknown, never 0.
- ``durationNanos`` ends with the session's last observed work, since SQLAlchemy reports no end of a session.
"""

from __future__ import annotations

import threading
import time
import weakref
from enum import Enum

from sharpit.engine import otel

SOURCE = "orm"
MAX_TIMELINE_FLUSHES = 16  # OrmPayload.MAX_TIMELINE_FLUSHES


class FlushKind(Enum):
    AUTO = "auto"  # before a query
    COMMIT = "commit"  # of a transaction or a savepoint
    EXPLICIT = "explicit"  # ``flush()``, ``begin_nested()``
    UNKNOWN = "unknown"  # the stack does not say which


class FlushWindow:
    """One flush from its start to its end."""

    __slots__ = ("kind", "meter", "started_ns", "statement_ns", "statements")

    def __init__(self, meter: SessionMeter, kind: FlushKind) -> None:
        self.meter = meter
        self.kind = kind
        self.statements = meter.statements
        self.statement_ns = meter.statement_ns
        self.started_ns = time.perf_counter_ns()  # last, so the clock starts after the bookkeeping above


class SessionMeter:
    """One session's counters within one request. A session is used by one thread at a time, so nothing is locked."""

    __slots__ = (
        "acquisitions", "acquisitions_by_pool", "auto_flush_ns", "auto_flushes", "commit_flushes", "dirty", "entities",
        "epoch_ms", "flush_ns", "flushes", "incomplete", "last_ns", "opened_ns", "request_id", "statement_ns",
        "statements", "thread", "timeline", "trace_id", "unknown_flush_ns", "unknown_flushes", "wrote",
    )  # fmt: skip

    def __init__(self, request_id: str | None) -> None:
        self.request_id = request_id
        self.acquisitions = self.statements = self.statement_ns = self.dirty = 0
        self.acquisitions_by_pool: dict[object, int] = {}
        self.unknown_flushes = self.unknown_flush_ns = 0
        self.flushes = self.commit_flushes = self.flush_ns = self.auto_flushes = self.auto_flush_ns = 0
        self.incomplete = False  # the session may have statements or a connection that are not counted here
        self.entities: int | None = None  # the most seen at once; None while never read
        self.wrote: bool | None = False  # None: a statement ran whose effect sharpit does not know
        self.timeline: list[dict[str, object]] = []
        self.thread = threading.current_thread().name
        self.trace_id = otel.current_trace_id()
        self.epoch_ms = time.time_ns() // 1_000_000
        self.opened_ns = self.last_ns = time.perf_counter_ns()

    def acquired(self, pool: object | None) -> None:
        """Record one connection acquisition, keyed weakly by pool so two bound engines are not a re-acquisition."""
        self.acquisitions += 1
        if pool is None:
            key: object = None
        else:
            try:
                key = weakref.ref(pool)
            except TypeError:
                key = id(pool)
        self.acquisitions_by_pool[key] = self.acquisitions_by_pool.get(key, 0) + 1

    def statement(self, nanos: int, wrote: bool | None) -> None:
        self.statements += 1
        self.statement_ns += nanos
        self.last_ns = time.perf_counter_ns()
        if wrote or (wrote is None and self.wrote is False):
            self.wrote = wrote

    def sample(self, entities: int) -> None:
        """The identity map holds ``entities`` now: the peak is at least that."""
        if self.entities is None or entities > self.entities:
            self.entities = entities

    def flush_ended(self, window: FlushWindow, ended_ns: int, entities: int) -> None:
        """A flush ended, or failed. An auto-flush counts when it executed a statement; its time always counts."""
        own = max(0, ended_ns - window.started_ns - (self.statement_ns - window.statement_ns))
        self.sample(entities)
        self.last_ns = ended_ns
        auto = None if window.kind is FlushKind.UNKNOWN else window.kind is FlushKind.AUTO
        if auto is None:
            self.unknown_flush_ns += own
            self.unknown_flushes += 1
        elif auto:
            self.auto_flush_ns += own
            if self.statements == window.statements:
                return
            self.auto_flushes += 1
        else:
            self.flush_ns += own
            self.flushes += 1
            self.commit_flushes += window.kind is FlushKind.COMMIT
        if len(self.timeline) < MAX_TIMELINE_FLUSHES:
            offset = window.started_ns - self.opened_ns
            self.timeline.append({"offsetNanos": offset, "durationNanos": own, "auto": auto, "entities": entities})

    def event(self) -> dict[str, object] | None:
        """The session's journal event, or ``None`` when it did no database work."""
        if not (self.statements or self.flushes or self.auto_flushes or self.unknown_flushes or self.incomplete):
            return None
        known = not self.incomplete
        return {
            "source": SOURCE,
            "epochMillis": self.epoch_ms,
            "durationNanos": self.last_ns - self.opened_ns,
            "traceId": self.trace_id,
            "thread": self.thread,
            "requestId": self.request_id,
            "failedOrSlow": False,
            "persistenceUnit": None,
            "statementsIncomplete": self.incomplete,
            "statements": self.statements if known else None,
            "statementNanos": self.statement_ns if known else None,
            "connectionAcquisitions": self.acquisitions if known else None,
            "maxPoolAcquisitions": max(self.acquisitions_by_pool.values(), default=0) if known else None,
            "acquisitionNanos": None,  # not measured
            "flushes": self.flushes,
            "commitFlushes": self.commit_flushes,
            "flushNanos": self.flush_ns if known else None,
            "partialFlushes": self.auto_flushes if known else None,
            "partialFlushNanos": self.auto_flush_ns if known else None,
            "unknownFlushes": self.unknown_flushes,
            "unknownFlushNanos": self.unknown_flush_ns if known else None,
            "dirtyEntities": self.dirty,
            "entitiesInContext": self.entities,
            "entitiesLowerBound": True,
            "wrote": self.wrote if known or self.wrote else None,
            "flushTimeline": self.timeline if known else [{**flush, "durationNanos": None} for flush in self.timeline],
        }
