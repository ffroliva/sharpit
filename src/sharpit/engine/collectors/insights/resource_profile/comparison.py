"""Pure comparison of two finished Profile resources reports (BootUI ``ResourceProfileService``).

Compares samples of threads that were not waiting across a baseline and current recording in BootUI's
``RuntimeResourceProfileComparisonDto`` shape. Allocation and pinning values do not exist in Python, so their keys
stay ``None`` rather than emitting zero values that look measured.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

MAX_ROUTES = 20
MAX_COMPARED_ROUTES = 500
MAX_DIFF_FRAMES_PER_ROUTE = 64
MAX_FRAME_CHANGES = 6
NOT_RETAINED = "Requests no longer retained"

BASELINE_PINNED = "PINNED"
BASELINE_PREVIOUS = "PREVIOUS_RECORDING"

PIN_WITHOUT_SESSION_REASON = "Complete a Profile resources session before pinning it as a baseline."
ROUTES_TRUNCATED_LIMITATION = (
    f"More than {MAX_COMPARED_ROUTES} routes were sampled; routes beyond that bound are omitted from per-route "
    "comparison."
)
ROUTES_OMITTED_LIMITATION = (
    "Some sampled routes were omitted from the retained report; routes absent from it are not marked new or gone."
)
IN_MEMORY_BASELINE_LIMITATION = (
    "The retained baseline lives in memory only; restarting the process or running --reload clears it."
)

_DIFF_STATUSES = frozenset({"grew", "shrank", "new", "gone", "unchanged"})
_FRAME_FILE_SUFFIX = re.compile(r"\s+\([^()]*\)$")
_FRAME_LINE_SUFFIX = re.compile(r":\d+$")
_LENGTH_RATIO_TOLERANCE = 1.1
_SHARE_THRESHOLD = 5.0
_ROUTE_SAMPLE_MIN_DELTA = 3
_ROUTE_SAMPLE_PCT_THRESHOLD = 15.0


@dataclass(frozen=True)
class _FrameEntry:
    label: str
    samples: int


@dataclass(frozen=True)
class _MappedRoute:
    name: str
    requests: int
    samples: int
    frames: dict[str, _FrameEntry]
    frames_truncated: bool


@dataclass(frozen=True)
class _MappedReport:
    routes: dict[str, _MappedRoute]
    routes_truncated: bool


def frame_identity(frame: str) -> str:
    """Module and function identity of a frame label, without trailing file name or line number."""
    stripped = _FRAME_FILE_SUFFIX.sub("", frame.strip())
    return _FRAME_LINE_SUFFIX.sub("", stripped)


def pin_baseline_error(report: Mapping[str, Any] | None) -> str | None:
    """Reason pinning is refused when no finished session exists, or ``None`` when ``report`` can be pinned."""
    if report is not None and report.get("state") == "COMPLETED":
        return None
    return PIN_WITHOUT_SESSION_REASON


def comparison_limitations(
    current: Mapping[str, Any] | None,
    baseline: Mapping[str, Any] | None,
    *,
    routes_shown: bool = True,
) -> list[str]:
    """Limitation notes that apply when a baseline recording is retained or compared."""
    if baseline is None or baseline.get("state") != "COMPLETED":
        return []
    notes = [IN_MEMORY_BASELINE_LIMITATION]
    if routes_shown and current is not None and current is not baseline and current.get("state") == "COMPLETED":
        base_over, base_omitted = _route_bound_state(baseline)
        curr_over, curr_omitted = _route_bound_state(current)
        if base_over or curr_over:
            notes.append(ROUTES_TRUNCATED_LIMITATION)
        elif base_omitted or curr_omitted:
            notes.append(ROUTES_OMITTED_LIMITATION)
    return notes


def compare_profiles(
    current: Mapping[str, Any] | None,
    baseline: Mapping[str, Any] | None,
    *,
    pinned: bool = False,
    routes_shown: bool = True,
    frames_shown: bool = True,
    query: str | None = None,
) -> dict[str, Any] | None:
    """Compare two finished ``RuntimeResourceProfileDto`` dicts and return ``RuntimeResourceProfileComparisonDto``."""
    if current is None or baseline is None or current is baseline:
        return None
    if current.get("state") != "COMPLETED" or baseline.get("state") != "COMPLETED":
        return None

    base_samples = _non_neg_int(baseline.get("cpuSamples"))
    curr_samples = _non_neg_int(current.get("cpuSamples"))
    base_reqs = _non_neg_int(baseline.get("requests"))
    curr_reqs = _non_neg_int(current.get("requests"))

    header: dict[str, Any] = {
        "baselineSource": BASELINE_PINNED if pinned else BASELINE_PREVIOUS,
        "baselineSampler": baseline.get("sampler"),
        "baselineStartedAt": _int_or_none(baseline.get("startedAt")),
        "baselineFinishedAt": _int_or_none(baseline.get("finishedAt")),
        "baselineCpuSamples": base_samples,
        "deltaCpuSamples": curr_samples - base_samples,
        "baselineRequests": base_reqs,
        "deltaRequests": curr_reqs - base_reqs,
        "baselinePinnedEvents": None,
        "deltaPinnedEvents": None,
        "baselinePinnedDurationMicros": None,
        "deltaPinnedDurationMicros": None,
    }
    if not routes_shown:
        return {**header, "routes": [], "routesOmitted": 0}

    base_joined = max(0, base_samples - _non_neg_int(baseline.get("outsideSamples")))
    curr_joined = max(0, curr_samples - _non_neg_int(current.get("outsideSamples")))
    base_mapped = _map_routes(baseline, frames_shown=frames_shown)
    curr_mapped = _map_routes(current, frames_shown=frames_shown)
    share_only = _different_session_lengths(baseline, current)

    route_names = dict.fromkeys([*curr_mapped.routes, *base_mapped.routes])
    diffs = [
        _diff_route(name, base_mapped, curr_mapped, base_joined, curr_joined, share_only=share_only)
        for name in route_names
    ]
    diffs.sort(key=_route_diff_sort_key)

    needle = query.strip().lower() if query and query.strip() else None
    filtered = diffs if needle is None else [row for row in diffs if _matches_route_diff(row, needle)]
    omitted = max(0, len(filtered) - MAX_ROUTES)
    return {**header, "routes": filtered[:MAX_ROUTES], "routesOmitted": omitted}


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _non_neg_int(value: Any) -> int:
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed > 0 else 0


def _mapping_list(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast(Mapping[str, Any], item) for item in cast(list[Any], value) if isinstance(item, Mapping)]


def _round1(value: float) -> float:
    rounded = math.floor(value * 10.0 + 0.5) / 10.0
    return 0.0 if rounded == 0.0 else rounded


def _share_percent(part: int, whole: int) -> float:
    return 0.0 if whole <= 0 else _round1(100.0 * part / whole)


def _session_duration_ms(report: Mapping[str, Any]) -> int | None:
    started = _int_or_none(report.get("startedAt"))
    finished = _int_or_none(report.get("finishedAt"))
    ends = _int_or_none(report.get("endsAt"))
    if started is not None:
        if finished is not None and finished > started:
            stop = min(finished, ends) if ends is not None and ends > started else finished
            return stop - started
        if ends is not None and ends > started:
            return ends - started
    max_seconds = _int_or_none(report.get("maxDurationSeconds"))
    return max_seconds * 1000 if max_seconds is not None and max_seconds > 0 else None


def _different_session_lengths(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    base_ms = _session_duration_ms(baseline)
    curr_ms = _session_duration_ms(current)
    if base_ms is None or curr_ms is None:
        return False
    return max(base_ms, curr_ms) > min(base_ms, curr_ms) * _LENGTH_RATIO_TOLERANCE


def _route_bound_state(report: Mapping[str, Any]) -> tuple[bool, bool]:
    omitted = _non_neg_int(report.get("routesOmitted"))
    eligible = sum(
        1
        for entry in _mapping_list(report.get("routes"))
        if isinstance(entry.get("route"), str) and entry["route"] != NOT_RETAINED
    )
    over_max = eligible > MAX_COMPARED_ROUTES or eligible + omitted > MAX_COMPARED_ROUTES
    return over_max, omitted > 0


def _map_frames(raw_frames: Any, *, frames_shown: bool) -> tuple[dict[str, _FrameEntry], bool]:
    if not frames_shown:
        return {}, False
    totals: dict[str, int] = {}
    best_label: dict[str, tuple[int, str]] = {}
    for item in _mapping_list(raw_frames):
        raw_label = item.get("frame")
        if not isinstance(raw_label, str) or not raw_label:
            continue
        samples = _non_neg_int(item.get("samples"))
        if samples <= 0:
            continue
        key = frame_identity(raw_label)
        totals[key] = totals.get(key, 0) + samples
        prev = best_label.get(key)
        if prev is None or samples > prev[0] or (samples == prev[0] and raw_label < prev[1]):
            best_label[key] = (samples, raw_label)
    ordered = sorted(totals.items(), key=lambda pair: (-pair[1], pair[0]))
    truncated = len(ordered) > MAX_DIFF_FRAMES_PER_ROUTE
    bounded = {key: _FrameEntry(best_label[key][1], total) for key, total in ordered[:MAX_DIFF_FRAMES_PER_ROUTE]}
    return bounded, truncated


def _map_routes(report: Mapping[str, Any], *, frames_shown: bool) -> _MappedReport:
    mapped: list[_MappedRoute] = []
    for item in _mapping_list(report.get("routes")):
        name = item.get("route")
        if not isinstance(name, str) or name == NOT_RETAINED:
            continue
        frames, frames_truncated = _map_frames(item.get("hotFrames"), frames_shown=frames_shown)
        mapped.append(
            _MappedRoute(
                name=name,
                requests=_non_neg_int(item.get("requests")),
                samples=_non_neg_int(item.get("cpuSamples")),
                frames=frames,
                frames_truncated=frames_truncated,
            )
        )
    mapped.sort(key=lambda route: (-route.samples, route.name))
    truncated = len(mapped) > MAX_COMPARED_ROUTES or _non_neg_int(report.get("routesOmitted")) > 0
    kept = {route.name: route for route in mapped[:MAX_COMPARED_ROUTES]}
    return _MappedReport(routes=kept, routes_truncated=truncated)


def _samples_changed(b_samples: int, c_samples: int, d_share: float, *, share_only: bool) -> tuple[bool, bool]:
    if share_only:
        return d_share >= _SHARE_THRESHOLD, d_share <= -_SHARE_THRESHOLD
    d_samples = c_samples - b_samples
    grew = d_share >= _SHARE_THRESHOLD or (
        d_samples >= _ROUTE_SAMPLE_MIN_DELTA
        and (b_samples == 0 or (c_samples - b_samples) * 100.0 / b_samples >= _ROUTE_SAMPLE_PCT_THRESHOLD)
    )
    shrank = d_share <= -_SHARE_THRESHOLD or (
        d_samples <= -_ROUTE_SAMPLE_MIN_DELTA
        and b_samples > 0
        and (b_samples - c_samples) * 100.0 / b_samples >= _ROUTE_SAMPLE_PCT_THRESHOLD
    )
    return grew, shrank


def _route_status(
    base: _MappedRoute | None,
    current: _MappedRoute | None,
    *,
    base_truncated: bool,
    curr_truncated: bool,
    d_share: float,
    share_only: bool,
) -> str:
    if base is None:
        return "UNCHANGED" if base_truncated else "NEW"
    if current is None:
        return "UNCHANGED" if curr_truncated else "GONE"
    grew, shrank = _samples_changed(base.samples, current.samples, d_share, share_only=share_only)
    if grew:
        return "GREW"
    if shrank:
        return "SHRANK"
    return "UNCHANGED"


def _diff_route(
    name: str,
    base_report: _MappedReport,
    curr_report: _MappedReport,
    base_joined: int,
    curr_joined: int,
    *,
    share_only: bool,
) -> dict[str, Any]:
    base = base_report.routes.get(name)
    current = curr_report.routes.get(name)
    b_req = 0 if base is None else base.requests
    c_req = 0 if current is None else current.requests
    b_samples = 0 if base is None else base.samples
    c_samples = 0 if current is None else current.samples
    b_share = _share_percent(b_samples, base_joined)
    c_share = _share_percent(c_samples, curr_joined)
    d_share = _round1(c_share - b_share)

    status = _route_status(
        base,
        current,
        base_truncated=base_report.routes_truncated,
        curr_truncated=curr_report.routes_truncated,
        d_share=d_share,
        share_only=share_only,
    )
    frame_changes = _diff_frames(
        {} if base is None else base.frames,
        {} if current is None else current.frames,
        b_samples,
        c_samples,
        base_truncated=base is not None and base.frames_truncated,
        curr_truncated=current is not None and current.frames_truncated,
        share_only=share_only,
    )
    return {
        "route": name,
        "status": status,
        "baselineRequests": b_req,
        "currentRequests": c_req,
        "deltaRequests": c_req - b_req,
        "baselineCpuSamples": b_samples,
        "currentCpuSamples": c_samples,
        "deltaCpuSamples": c_samples - b_samples,
        "baselineCpuShare": b_share,
        "currentCpuShare": c_share,
        "deltaCpuShare": d_share,
        "baselineAllocatedBytes": None,
        "currentAllocatedBytes": None,
        "deltaAllocatedBytes": None,
        "baselinePinnedEvents": None,
        "currentPinnedEvents": None,
        "deltaPinnedEvents": None,
        "baselinePinnedDurationMicros": None,
        "currentPinnedDurationMicros": None,
        "deltaPinnedDurationMicros": None,
        "frameChanges": frame_changes,
    }


def _frame_status(
    b: int,
    c: int,
    d_share: float,
    min_delta: int,
    *,
    base_truncated: bool,
    curr_truncated: bool,
    share_only: bool,
) -> str | None:
    if (b == 0 and base_truncated) or (c == 0 and curr_truncated):
        return None
    if b == 0 and c > 0:
        return None if (c < min_delta and abs(d_share) < _SHARE_THRESHOLD) else "NEW"
    if b > 0 and c == 0:
        return None if (b < min_delta and abs(d_share) < _SHARE_THRESHOLD) else "GONE"
    if b == 0 and c == 0:
        return None
    if share_only:
        if abs(d_share) < _SHARE_THRESHOLD:
            return None
        return "GREW" if d_share > 0 else "SHRANK"
    if abs(c - b) < min_delta and abs(d_share) < _SHARE_THRESHOLD:
        return None
    return "GREW" if (c > b or (c == b and d_share > 0)) else "SHRANK"


def _diff_frames(
    base_frames: Mapping[str, _FrameEntry],
    curr_frames: Mapping[str, _FrameEntry],
    b_route_samples: int,
    c_route_samples: int,
    *,
    base_truncated: bool,
    curr_truncated: bool,
    share_only: bool,
) -> list[dict[str, Any]]:
    min_delta = 2 if max(b_route_samples, c_route_samples) >= 10 else 1
    changes: list[dict[str, Any]] = []
    for key in dict.fromkeys([*curr_frames, *base_frames]):
        b_entry = base_frames.get(key)
        c_entry = curr_frames.get(key)
        b = 0 if b_entry is None else b_entry.samples
        c = 0 if c_entry is None else c_entry.samples
        b_share = _share_percent(b, b_route_samples)
        c_share = _share_percent(c, c_route_samples)
        d_share = _round1(c_share - b_share)
        status = _frame_status(
            b,
            c,
            d_share,
            min_delta,
            base_truncated=base_truncated,
            curr_truncated=curr_truncated,
            share_only=share_only,
        )
        if status is None:
            continue
        label = c_entry.label if c_entry is not None else (b_entry.label if b_entry is not None else key)
        changes.append(
            {
                "frame": label,
                "status": status,
                "baselineSamples": b,
                "currentSamples": c,
                "deltaSamples": c - b,
                "baselineShare": b_share,
                "currentShare": c_share,
                "deltaShare": d_share,
            }
        )
    if share_only:
        changes.sort(key=lambda f: (-abs(f["deltaShare"]), -abs(f["deltaSamples"]), -f["currentSamples"], f["frame"]))
    else:
        changes.sort(key=lambda f: (-abs(f["deltaSamples"]), -abs(f["deltaShare"]), -f["currentSamples"], f["frame"]))
    return changes[:MAX_FRAME_CHANGES]


def _route_diff_sort_key(diff: Mapping[str, Any]) -> tuple[int, float, int, int, str]:
    return (
        1 if diff["status"] == "UNCHANGED" else 0,
        -abs(float(diff["deltaCpuShare"])),
        -abs(int(diff["deltaCpuSamples"])),
        -int(diff["currentCpuSamples"]),
        str(diff["route"]),
    )


def _matches_route_diff(diff: Mapping[str, Any], needle: str) -> bool:
    if needle in _DIFF_STATUSES:
        return str(diff.get("status", "")).lower() == needle
    if needle in str(diff.get("route", "")).lower():
        return True
    return any(needle in str(frame.get("frame", "")).lower() for frame in diff.get("frameChanges", ()))
