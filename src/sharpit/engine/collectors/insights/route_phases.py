"""One request's time split into phases (BootUI ``RouteTimeBreakdown.Breakdown`` and ``Totals``).

sharpit's http event has a monotonic start (``startNanos``) but no handler or response marks and no authentication
time, so a request has the phases of its recorded work and the unattributed rest. A statement, an outbound HTTP call and
an AI call are placed as BootUI places them (``RouteTimeBreakdown.interval``: the work ends at ``completedNanos`` and
began ``durationNanos`` before, both against the request's ``startNanos`` on one ``perf_counter_ns`` clock, clipped to
the request). Time that several cover counts once, for the first of them in ``CALLS``. A request without ``startNanos``
is unplaced, never guessed from wall clocks, and a call without a time stays unattributed.
Connection waits (the ``connection`` event's ``waitNanos`` is always null), authorization and message sends have no
producer. ORM flushes are carved out of the unattributed span from each session's total flush time (BootUI
``Phase.HIBERNATE``), except when the request's ORM flush timings are incomplete.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sharpit.engine.collectors.insights.orm_totals import OrmTotals
from sharpit.engine.collectors.insights.requests import Request, count
from sharpit.engine.collectors.insights.text import median, millis

SQL, REST_CLIENT, AI_CALLS = "SQL", "REST client", "AI calls"
ORM_FLUSHES, UNATTRIBUTED = "ORM flushes", "Unattributed"
PHASES = (SQL, REST_CLIENT, AI_CALLS, ORM_FLUSHES, UNATTRIBUTED)  # BootUI's order among those sharpit can place
# each placed phase and its source, the one that names shared time first (BootUI ``precedence``): an AI call names the
# HTTP call that carried it, while a statement inside it, such as a tool's, stays its own
CALLS = ((SQL, "sql"), (AI_CALLS, "ai"), (REST_CLIENT, "rest-client"))
COLUMNS = ["Phase", "Total (ms)", "Share", "Median per request (ms)"]
OVERLAP = "Overlapping calls, counted once above"


@dataclass(frozen=True)
class Breakdown:
    request: Request
    duration: int
    phases: dict[str, int]  # only phases with time
    overlap: int
    orm_incomplete: bool = False


def _interval(event: dict[str, object], start_nanos: int, duration: int) -> tuple[int, int] | None:
    """The span of a statement or a call on its request, clipped to it; ``None`` without a time or outside it."""
    completed, took = count(event.get("completedNanos")), count(event.get("durationNanos"))
    if completed is None or completed < 0 or took is None or took <= 0:
        return None
    end = completed - start_nanos
    low, high = max(0, end - took), min(duration, end)
    return (low, high) if high > low else None


def union_nanos(spans: Iterable[tuple[int, int]]) -> int:
    """The time that spans of non-negative instants cover, overlaps counted once."""
    union, reach = 0, 0
    for low, high in sorted(spans):
        union += max(0, high - max(low, reach))
        reach = max(reach, high)
    return union


def breakdown_of(request: Request, orm: OrmTotals | None) -> Breakdown | None:
    """``Breakdown.of``: ``None`` when the request has no monotonic start or no duration (counted as unplaced)."""
    if request.start_nanos is None or request.duration_nanos is None:
        return None
    duration = request.duration_nanos
    phases: dict[str, int] = {}
    spans: list[tuple[int, int]] = []
    union = 0
    for phase, source in CALLS:
        events = request.children[source]
        spans += [span for e in events if (span := _interval(e, request.start_nanos, duration)) is not None]
        covered = union_nanos(spans)
        phases[phase], union = covered - union, covered
    unattributed = duration - union
    orm_flushes = 0
    orm_incomplete = False
    if orm is not None:
        if orm.total_flush_nanos is None:
            orm_incomplete = True
        else:
            orm_flushes = min(unattributed, orm.total_flush_nanos)
            unattributed -= orm_flushes
    phases |= {ORM_FLUSHES: orm_flushes, UNATTRIBUTED: unattributed}
    overlap = sum(high - low for low, high in spans) - union
    return Breakdown(request, duration, {p: t for p, t in phases.items() if t > 0}, overlap, orm_incomplete)


def percent(part: int, whole: int) -> str:
    return f"{int(part * 100 / whole + 0.5)} %"


@dataclass(frozen=True)
class Totals:
    """Every phase over a route's requests: in total, and per request for its median."""

    per_phase: dict[str, list[int]]  # phase -> its time in each breakdown, in order
    total: int
    overlap: int
    durations: list[int]

    @classmethod
    def of(cls, breakdowns: list[Breakdown]) -> Totals:
        per_phase = {
            p: [b.phases.get(p, 0) for b in breakdowns] for p in PHASES if any(p in b.phases for b in breakdowns)
        }
        return cls(per_phase, sum(b.duration for b in breakdowns), sum(b.overlap for b in breakdowns),
                   [b.duration for b in breakdowns])  # fmt: skip

    @property
    def whole(self) -> int:
        """The total as a divisor (never 0)."""
        return max(1, self.total)

    def ranked(self) -> list[tuple[str, int]]:
        """Phases and their total time, most time first (a tie keeps ``PHASES`` order)."""
        return sorted(((p, sum(v)) for p, v in self.per_phase.items()), key=lambda pair: -pair[1])

    def only_unattributed(self) -> bool:
        """No time at all was placed in a named phase: no phase marks, and no recorded call took time."""
        return all(p == UNATTRIBUTED or sum(v) == 0 for p, v in self.per_phase.items())

    def rows(self) -> list[list[str]]:
        rows = [
            [phase, millis(sum(v)), percent(sum(v), self.whole), millis(median(v))]
            for phase, v in self.per_phase.items()
            if sum(v)
        ]
        return [*rows, [OVERLAP, millis(self.overlap), "", ""]] if self.overlap > 0 else rows
