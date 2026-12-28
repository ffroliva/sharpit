"""``gc-inflated-latency``: BootUI ``E/insights/GcInflatedLatency.java``. The share of a route's slowest requests during
which a garbage-collection pause completed, against the share of its other requests, with the time the pauses overlapped
them. It says that a pause completed during a request, never that it caused its latency.

A route's slowest requests are its slowest tenth, and at least five, so a route needs ten measured requests to be
compared. It is observed when pauses completed during at least two of them, and during at least twice as large a share
of them as of the other requests.

Deviations: the pauses are numbers of the ``http`` event itself (``engine/sensors/gc_pauses.py``), as are their overlap
and the oldest generation; BootUI joins ``gc`` events by collector and id, and names the collectors.
"""

from __future__ import annotations

from typing import NamedTuple

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, count, ids_withheld, requests_by_route
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted, millis
from sharpit.engine.sensors.gc_pauses import OLDEST_GENERATION, PAUSE_NANOS, PAUSES, TRUNCATED

KIND = "gc-inflated-latency"
TITLE = "Pauses during slow requests"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"http", "gc"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True

MIN_SLOW_REQUESTS = 5  # the fewest slowest requests compared
MIN_MEASURED_REQUESTS = 2 * MIN_SLOW_REQUESTS  # so that the slowest have others to be compared with
MIN_SLOW_WITH_PAUSE = 2  # the slowest requests during which a pause must have completed
COMPARE = (
    "Compare each pause time with its request's duration: a pause that is a small part of it does not explain the "
    "latency."
)
TUNE = (
    "If pauses recur, call `gc.freeze()` once start-up is complete, which leaves the objects of start-up out of every "
    "later collection, raise the thresholds with `gc.set_threshold`, or keep fewer long-lived objects, such as large "
    "in-process caches."
)
EXERCISE = "Exercise the route more, then refresh."
OVERLAP = (
    "Pause time is how long the pauses overlapped each request: one pause counts for every request it overlapped, and "
    "a request may not have stood still for all of it."
)
FLOOR = "Some requests ran during more collections than are kept per request, so their counts are a floor."


class _Measured(NamedTuple):
    request: Request
    pauses: int
    nanos: int
    oldest_generation: int | None
    truncated: bool


def not_applicable(snapshot: Snapshot) -> str | None:
    return ids_withheld(snapshot, "a route's slowest requests cannot be told apart")


def evaluate(snapshot: Snapshot) -> Evaluation:
    # ``firstRequestIsCold``: a route's first request is its cold one only while the journal lost and cleared nothing
    first_is_cold = int(snapshot.status["evictedEvents"]) == 0 and snapshot.clears == 0
    events = {str(event.get("requestId")): event for event in snapshot.records["http"] if PAUSES in event}
    findings: list[Finding] = []
    eligible = 0
    for route, requests in requests_by_route(snapshot).items():
        warm = requests[1:] if first_is_cold else requests
        measured = [_measured(r, events[r.request_id]) for r in warm if r.request_id in events]
        eligible += len(measured)
        if (finding := _compared(route, measured)) is not None:
            findings.append(finding)
    return Evaluation(eligible, findings)


def _measured(request: Request, event: dict[str, object]) -> _Measured:
    pauses, nanos = count(event.get(PAUSES)) or 0, count(event.get(PAUSE_NANOS)) or 0
    return _Measured(request, pauses, nanos, count(event.get(OLDEST_GENERATION)), event.get(TRUNCATED) is True)


def _compared(route: str, measured: list[_Measured]) -> Finding | None:
    paused = [m for m in measured if m.pauses]
    if not paused:
        return None
    measured.sort(key=_slowest_first)
    paused.sort(key=_slowest_first)
    if len(measured) < MIN_MEASURED_REQUESTS:
        # one pause during a young route's request is routine, so only a repeated one is worth naming
        return _insufficient(route, len(measured), paused) if len(paused) >= MIN_SLOW_WITH_PAUSE else None
    slow_count = max(MIN_SLOW_REQUESTS, (len(measured) + 9) // 10)
    slow = [m for m in measured[:slow_count] if m.pauses]
    others, other_paused = len(measured) - slow_count, len(paused) - len(slow)
    # slow share >= 2 x other share, compared without division
    if len(slow) < MIN_SLOW_WITH_PAUSE or len(slow) * others < 2 * other_paused * slow_count:
        return None
    return Finding(
        key=route,
        subject=route,
        sufficient=True,
        sentence=(
            f"A garbage-collection pause completed during {len(slow)} of `{route}`'s {slow_count} slowest requests "
            f"({_percent(len(slow), slow_count)}), against {_percent(other_paused, others)} of its other "
            f"{counted(others, 'request')}; summed over those requests, the pauses overlapped them for "
            f"{millis(sum(m.nanos for m in slow))} ms."
        ),
        eligible=slow_count,
        affected=len(slow),
        what_to_check=[COMPARE, TUNE],
        exemplar_request_ids=[m.request.request_id for m in slow],
        columns=["Request", "Duration (ms)", "Pauses", "Pause time (ms)", "Oldest generation"],
        rows=[[*_row(m), millis(m.nanos), str(m.oldest_generation)] for m in slow],
        limitations=[OVERLAP, FLOOR] if any(m.truncated for m in slow) else [OVERLAP],
    )


def _insufficient(route: str, measured: int, paused: list[_Measured]) -> Finding:
    return Finding(
        key=route,
        subject=route,
        sufficient=False,
        sentence=(
            f"A pause completed during {len(paused)} of `{route}`'s {counted(measured, 'measured request')}; comparing "
            f"its slowest requests with the others needs {MIN_MEASURED_REQUESTS}."
        ),
        eligible=measured,
        affected=len(paused),
        what_to_check=[EXERCISE],
        exemplar_request_ids=[m.request.request_id for m in paused],
        columns=["Request", "Duration (ms)", "Pauses"],
        rows=[_row(m) for m in paused],
        limitations=[],
    )


def _slowest_first(measured: _Measured) -> tuple[int, str]:
    return -(measured.request.duration_nanos or 0), measured.request.request_id


def _row(measured: _Measured) -> list[str]:
    request = measured.request
    return [request.request_id, millis(request.duration_nanos or 0), str(measured.pauses)]


def _percent(part: int, whole: int) -> str:
    return f"{int(100 * part / whole + 0.5)} %"
