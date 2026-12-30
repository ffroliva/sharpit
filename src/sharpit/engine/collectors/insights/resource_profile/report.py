"""The report of one session in BootUI's ``RuntimeResourceProfileDto`` (``ResourceProfileService``).

Python counts neither allocations nor pinned virtual threads per stack sample, so their keys are ``None``: a zero would
read as measured.
"""

from __future__ import annotations

import copy
import functools
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

from sharpit.engine.collectors.insights.resource_profile.attribution import Label, StackSamples
from sharpit.engine.collectors.insights.resource_profile.sampler import Session

MAX_ROUTES = 20  # RuntimeResourceProfileDto.MAX_ROUTES
MAX_FRAMES = 5  # RuntimeResourceProfileRouteDto.MAX_FRAMES
SAMPLER = "sys._current_frames"
NOT_RETAINED = "Requests no longer retained"
ROUTES_HIDDEN = (
    "The http-exchanges panel is disabled, so the samples are not listed by route; the session's totals still count "
    "every sampled request."
)
FRAMES_HIDDEN = "The frames are withheld under METADATA_ONLY exposure."
NOT_SELECTED = f"Requests that request sampling did not select are counted under {NOT_RETAINED}."
LIMITATIONS = (
    "Work is counted in samples of threads that were not waiting, taken about every 50 ms, less often with hundreds of "
    "threads (sys._current_frames), not as a measured time.",
    "A thread inside a C call counts as not waiting, whether it blocks (time.sleep, a database driver) or works in a C "
    "extension that released the GIL: Python shows the line that made the call either way.",
    "Allocated memory and virtual-thread pinning are not measured in Python.",
    "Work whose request cannot be read counts as outside requests: on a raw executor or asyncio.to_thread, in a plain "
    "event-loop callback, or inside SQLAlchemy's asyncio extension, which runs it in a greenlet.",
    f"A request that had not ended when the session ended is counted under {NOT_RETAINED}.",
)


def dto(state: str, max_seconds: float, reason: str | None = None, session: Session | None = None) -> dict[str, Any]:
    """The report without samples: before, during and instead of a session."""
    return {
        "state": state, "reason": reason, "sampler": None if session is None else SAMPLER,
        "startedAt": None if session is None else session.started_at,
        "endsAt": None if session is None else session.ends_at,
        "finishedAt": None if session is None else session.finished_at,
        "maxDurationSeconds": int(max_seconds), "cpuSamples": 0, "outsideSamples": 0, "requests": 0,
        "virtualThreadPinningSupported": False, "pinnedEvents": None, "outsidePinnedEvents": None,
        "pinnedDurationMicros": None, "routes": [], "routesOmitted": 0, "limitations": [],
        "baselinePinned": False, "baselineStartedAt": None, "baselineFinishedAt": None, "comparison": None,
    }  # fmt: skip


def finished(
    samples: StackSamples,
    session: Session,
    max_seconds: float,
    routes: Mapping[str, str],
    mask: Callable[[str], str],
    notes: list[str],
) -> dict[str, Any]:
    """The whole report, no route or frame cut: a comparison must know what one of two sessions lacks."""
    requests: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    frames: dict[str, Counter[str]] = {}
    once = functools.cache(mask)

    def shown(label: Label) -> str:
        # each name alone: beside its line number a name such as ``token.py`` reads as a key with its value
        module, function, line, file = label
        return f"{once(module)}.{once(function)} ({once(file)}:{line})"

    for request_id, kept in samples.requests.items():
        route = once(routes[request_id]) if request_id in routes else NOT_RETAINED
        requests[route] += 1
        counts[route] += kept.samples
        hot = frames.setdefault(route, Counter())
        for label, count in kept.frames.items():
            hot[shown(label)] += count
    limitations = [*LIMITATIONS, *notes]
    if samples.requests_truncated:
        limitations.append("Samples of requests beyond the first 10,000 were not joined.")
    if samples.frames_truncated:
        limitations.append("Frames beyond the first 50,000 of the session were not kept.")
    return {
        **dto(session.state, max_seconds, None, session),
        "cpuSamples": samples.samples,
        "outsideSamples": samples.outside,
        "requests": len(samples.requests),
        "routes": [_route(name, requests[name], count, frames[name]) for name, count in _most_first(counts)],
        "limitations": limitations,
    }


def _most_first(counts: Counter[str]) -> list[tuple[str, int]]:
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _route(name: str, requests: int, samples: int, frames: Counter[str]) -> dict[str, Any]:
    return {
        "route": name, "requests": requests, "cpuSamples": samples, "allocatedBytes": None, "virtualThreads": False,
        "hotFrames": [{"frame": frame, "samples": count} for frame, count in _most_first(frames)],
        "pinnedEvents": None, "pinnedDurationMicros": None, "pinnedFrames": [],
    }  # fmt: skip


def cut(report: dict[str, Any], *, routes_shown: bool) -> dict[str, Any]:
    """``report`` as a reader sees it: the first routes and frames, or no route while its panel is off. A copy: what
    the reader does to it stays out of the stored report."""
    if not routes_shown:
        return copy.deepcopy({**report, "routes": [], "limitations": [*report["limitations"], ROUTES_HIDDEN]})
    routes = [{**row, "hotFrames": row["hotFrames"][:MAX_FRAMES]} for row in report["routes"][:MAX_ROUTES]]
    return copy.deepcopy({**report, "routes": routes, "routesOmitted": len(report["routes"]) - len(routes)})
