"""Pure comparison of two finished Profile resources reports (BootUI ``ResourceProfileService``)."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.collectors.insights.resource_profile.comparison import (
    BASELINE_PINNED,
    BASELINE_PREVIOUS,
    IN_MEMORY_BASELINE_LIMITATION,
    MAX_COMPARED_ROUTES,
    MAX_DIFF_FRAMES_PER_ROUTE,
    MAX_FRAME_CHANGES,
    MAX_ROUTES,
    NOT_RETAINED,
    PIN_WITHOUT_SESSION_REASON,
    ROUTES_OMITTED_LIMITATION,
    ROUTES_TRUNCATED_LIMITATION,
    compare_profiles,
    comparison_limitations,
    frame_identity,
    pin_baseline_error,
)

COMPARISON_KEYS = [
    "baselineSource",
    "baselineSampler",
    "baselineStartedAt",
    "baselineFinishedAt",
    "baselineCpuSamples",
    "deltaCpuSamples",
    "baselineRequests",
    "deltaRequests",
    "baselinePinnedEvents",
    "deltaPinnedEvents",
    "baselinePinnedDurationMicros",
    "deltaPinnedDurationMicros",
    "routes",
    "routesOmitted",
]

ROUTE_DIFF_KEYS = [
    "route",
    "status",
    "baselineRequests",
    "currentRequests",
    "deltaRequests",
    "baselineCpuSamples",
    "currentCpuSamples",
    "deltaCpuSamples",
    "baselineCpuShare",
    "currentCpuShare",
    "deltaCpuShare",
    "baselineAllocatedBytes",
    "currentAllocatedBytes",
    "deltaAllocatedBytes",
    "baselinePinnedEvents",
    "currentPinnedEvents",
    "deltaPinnedEvents",
    "baselinePinnedDurationMicros",
    "currentPinnedDurationMicros",
    "deltaPinnedDurationMicros",
    "frameChanges",
]

FRAME_DIFF_KEYS = [
    "frame",
    "status",
    "baselineSamples",
    "currentSamples",
    "deltaSamples",
    "baselineShare",
    "currentShare",
    "deltaShare",
]


def _frame(label: str, samples: int) -> dict[str, Any]:
    return {"frame": label, "samples": samples}


def _route(
    name: str,
    *,
    requests: int = 1,
    samples: int = 10,
    hot_frames: list[dict[str, Any]] | None = None,
    allocated_bytes: int | None = None,
    pinned_events: int | None = None,
    pinned_duration_micros: int | None = None,
) -> dict[str, Any]:
    return {
        "route": name,
        "requests": requests,
        "cpuSamples": samples,
        "allocatedBytes": allocated_bytes,
        "virtualThreads": False,
        "hotFrames": [] if hot_frames is None else hot_frames,
        "pinnedEvents": pinned_events,
        "pinnedDurationMicros": pinned_duration_micros,
        "pinnedFrames": [],
    }


def _report(
    routes: list[dict[str, Any]],
    *,
    state: str = "COMPLETED",
    sampler: str | None = "python.sys._current_frames",
    started_at: int | None = 1_000,
    ends_at: int | None = 31_000,
    finished_at: int | None = 31_000,
    max_duration_seconds: int = 30,
    cpu_samples: int | None = None,
    outside_samples: int = 0,
    requests: int | None = None,
    routes_omitted: int = 0,
    pinning_supported: bool = False,
    pinned_events: int | None = None,
    outside_pinned_events: int | None = None,
    pinned_duration_micros: int | None = None,
) -> dict[str, Any]:
    joined_samples = sum(int(route["cpuSamples"]) for route in routes)
    total_requests = sum(int(route["requests"]) for route in routes)
    return {
        "state": state,
        "reason": None,
        "sampler": sampler,
        "startedAt": started_at,
        "endsAt": ends_at,
        "finishedAt": finished_at,
        "maxDurationSeconds": max_duration_seconds,
        "cpuSamples": joined_samples + outside_samples if cpu_samples is None else cpu_samples,
        "outsideSamples": outside_samples,
        "requests": total_requests if requests is None else requests,
        "virtualThreadPinningSupported": pinning_supported,
        "pinnedEvents": pinned_events,
        "outsidePinnedEvents": outside_pinned_events,
        "pinnedDurationMicros": pinned_duration_micros,
        "routes": routes,
        "routesOmitted": routes_omitted,
        "limitations": [],
        "baselinePinned": False,
        "baselineStartedAt": None,
        "baselineFinishedAt": None,
        "comparison": None,
    }


# ported: ResourceProfileServiceTests.retainsBaselineAcrossRecordingsAndComputesRouteAndHotFrameDeltas
def test_retains_baseline_and_computes_route_and_hot_frame_deltas() -> None:
    baseline = _report(
        [
            _route(
                "GET /api/quote",
                requests=2,
                samples=20,
                hot_frames=[_frame("app.quote.price (quote.py:12)", 15), _frame("app.quote.tax (quote.py:40)", 5)],
            ),
            _route(
                "GET /api/legacy",
                requests=1,
                samples=10,
                hot_frames=[_frame("app.legacy.fetch (legacy.py:8)", 10)],
            ),
        ],
        started_at=1_000,
        ends_at=31_000,
        finished_at=31_000,
    )
    current = _report(
        [
            _route(
                "GET /api/quote",
                requests=5,
                samples=60,
                hot_frames=[
                    _frame("app.quote.price (quote.py:12)", 45),
                    _frame("app.quote.discount (quote.py:60)", 15),
                ],
            ),
            _route(
                "GET /api/new-route",
                requests=3,
                samples=40,
                hot_frames=[_frame("app.new.handle (new.py:22)", 40)],
            ),
        ],
        started_at=40_000,
        ends_at=70_000,
        finished_at=70_000,
    )

    assert compare_profiles(baseline, baseline, pinned=True) is None

    pinned_cmp = compare_profiles(current, baseline, pinned=True)
    assert pinned_cmp is not None
    assert list(pinned_cmp) == COMPARISON_KEYS
    assert pinned_cmp["baselineSource"] == BASELINE_PINNED
    assert pinned_cmp["baselineSampler"] == "python.sys._current_frames"
    assert pinned_cmp["baselineStartedAt"] == 1_000
    assert pinned_cmp["baselineFinishedAt"] == 31_000
    assert pinned_cmp["baselineCpuSamples"] == 30
    assert pinned_cmp["deltaCpuSamples"] == 70
    assert pinned_cmp["baselineRequests"] == 3
    assert pinned_cmp["deltaRequests"] == 5
    assert pinned_cmp["baselinePinnedEvents"] is None
    assert pinned_cmp["deltaPinnedEvents"] is None
    assert pinned_cmp["baselinePinnedDurationMicros"] is None
    assert pinned_cmp["deltaPinnedDurationMicros"] is None
    assert pinned_cmp["routesOmitted"] == 0

    by_route = {row["route"]: row for row in pinned_cmp["routes"]}
    assert set(by_route) == {"GET /api/quote", "GET /api/new-route", "GET /api/legacy"}
    for row in by_route.values():
        assert list(row) == ROUTE_DIFF_KEYS
        assert row["baselineAllocatedBytes"] is None
        assert row["currentAllocatedBytes"] is None
        assert row["deltaAllocatedBytes"] is None
        assert row["baselinePinnedEvents"] is None
        assert row["currentPinnedEvents"] is None
        assert row["deltaPinnedEvents"] is None
        assert row["baselinePinnedDurationMicros"] is None
        assert row["currentPinnedDurationMicros"] is None
        assert row["deltaPinnedDurationMicros"] is None

    quote = by_route["GET /api/quote"]
    assert quote["status"] == "GREW"
    assert quote["frameChanges"] != []
    for fc in quote["frameChanges"]:
        assert list(fc) == FRAME_DIFF_KEYS
    quote_frames = {fc["frame"]: fc for fc in quote["frameChanges"]}
    assert quote_frames["app.quote.price (quote.py:12)"]["status"] == "GREW"
    assert quote_frames["app.quote.discount (quote.py:60)"]["status"] == "NEW"
    assert quote_frames["app.quote.tax (quote.py:40)"]["status"] == "GONE"

    assert by_route["GET /api/new-route"]["status"] == "NEW"
    assert by_route["GET /api/legacy"]["status"] == "GONE"

    previous_cmp = compare_profiles(current, baseline, pinned=False)
    assert previous_cmp is not None
    assert previous_cmp["baselineSource"] == BASELINE_PREVIOUS

    only_new = compare_profiles(current, baseline, pinned=True, query="new")
    assert only_new is not None
    assert [row["route"] for row in only_new["routes"]] == ["GET /api/new-route"]

    only_gone = compare_profiles(current, baseline, pinned=True, query="GONE")
    assert only_gone is not None
    assert [row["route"] for row in only_gone["routes"]] == ["GET /api/legacy"]

    by_path = compare_profiles(current, baseline, pinned=True, query="/api/quote")
    assert by_path is not None
    assert [row["route"] for row in by_path["routes"]] == ["GET /api/quote"]

    by_frame = compare_profiles(current, baseline, pinned=True, query="discount")
    assert by_frame is not None
    assert [row["route"] for row in by_frame["routes"]] == ["GET /api/quote"]

    hidden = compare_profiles(current, baseline, pinned=True, routes_shown=False)
    assert hidden is not None
    assert hidden["routes"] == []
    assert hidden["routesOmitted"] == 0
    assert hidden["deltaCpuSamples"] == 70


def test_route_status_thresholds_percentage_points_and_sample_counts() -> None:
    # Percentage-point threshold: >= 5.0 pts GREW, <= -5.0 pts SHRANK, 4.9 pts UNCHANGED (when count < 15%).
    baseline = _report(
        [
            _route("GET /grew-pts", samples=50),
            _route("GET /shrank-pts", samples=50),
            _route("GET /near-edge", samples=100),
            _route("GET /grew-count", samples=20),
            _route("GET /below-pct", samples=21),
            _route("GET /below-samples", samples=10),
            _route("GET /shrank-count", samples=20),
            _route("GET /from-zero", samples=0),
            _route("GET /anchor", samples=729),
        ]
    )
    # Baseline joined total = 1000. Current joined total = 1000.
    current = _report(
        [
            _route("GET /grew-pts", samples=100),  # 5.0% -> 10.0% (+5.0 pts) => GREW
            _route("GET /shrank-pts", samples=0),  # 5.0% -> 0.0% (-5.0 pts) => SHRANK
            _route("GET /near-edge", samples=114),  # 10.0% -> 11.4% (+1.4 pts, +14 < 15%) => UNCHANGED
            _route("GET /grew-count", samples=23),  # +0.3 pts, +3 samples and +15.0% => GREW
            _route("GET /below-pct", samples=24),  # +0.3 pts, +3 samples but +14.29% < 15% => UNCHANGED
            _route("GET /below-samples", samples=12),  # +0.2 pts, +20% but +2 < 3 samples => UNCHANGED
            _route("GET /shrank-count", samples=17),  # -0.3 pts, -3 samples and -15.0% => SHRANK
            _route("GET /from-zero", samples=3),  # bCpu == 0 and +3 samples => GREW
            _route("GET /anchor", samples=707),  # 72.9% -> 70.7% (-2.2 pts, -3.0%) => UNCHANGED
        ]
    )

    cmp = compare_profiles(current, baseline)
    assert cmp is not None
    statuses = {row["route"]: row["status"] for row in cmp["routes"]}
    assert "GET /grew-pts" in statuses
    assert statuses["GET /grew-pts"] == "GREW"
    assert statuses["GET /shrank-pts"] == "SHRANK"
    assert statuses["GET /near-edge"] == "UNCHANGED"
    assert statuses["GET /grew-count"] == "GREW"
    assert statuses["GET /below-pct"] == "UNCHANGED"
    assert statuses["GET /below-samples"] == "UNCHANGED"
    assert statuses["GET /shrank-count"] == "SHRANK"
    assert statuses["GET /from-zero"] == "GREW"
    assert statuses["GET /anchor"] == "UNCHANGED"

    # Unchanged routes sort after changed routes.
    first_unchanged = next(i for i, row in enumerate(cmp["routes"]) if row["status"] == "UNCHANGED")
    assert all(row["status"] == "UNCHANGED" for row in cmp["routes"][first_unchanged:])


def test_frame_sample_threshold_depends_on_route_size() -> None:
    # Route with >= 10 samples requires >= 2 sample delta (or >= 5.0 pts share delta).
    big_base = _report(
        [
            _route(
                "GET /big",
                samples=50,
                hot_frames=[
                    _frame("app.big.noisy (big.py:1)", 10),
                    _frame("app.big.real (big.py:2)", 10),
                    _frame("app.big.rest (big.py:3)", 30),
                ],
            ),
            _route(
                "GET /small",
                samples=8,
                hot_frames=[
                    _frame("app.small.one (small.py:1)", 4),
                    _frame("app.small.rest (small.py:2)", 4),
                ],
            ),
        ]
    )
    big_curr = _report(
        [
            _route(
                "GET /big",
                samples=50,
                hot_frames=[
                    _frame("app.big.noisy (big.py:1)", 11),  # +1 sample (< 2), +2.0 pts (< 5.0) => skipped
                    _frame("app.big.real (big.py:2)", 12),  # +2 samples (>= 2), +4.0 pts => GREW
                    _frame("app.big.rest (big.py:3)", 27),  # -3 samples => SHRANK
                ],
            ),
            _route(
                "GET /small",
                samples=9,
                hot_frames=[
                    _frame("app.small.one (small.py:1)", 5),  # max(8, 9) < 10 => minSampleDelta=1 => GREW
                    _frame("app.small.rest (small.py:2)", 4),  # 50.0% -> 44.4% (-5.6 pts) => SHRANK
                ],
            ),
        ]
    )

    cmp = compare_profiles(big_curr, big_base)
    assert cmp is not None
    by_route = {row["route"]: row for row in cmp["routes"]}
    assert "GET /big" in by_route

    big_frames = {fc["frame"]: fc for fc in by_route["GET /big"]["frameChanges"]}
    assert "app.big.noisy (big.py:1)" not in big_frames
    assert big_frames["app.big.real (big.py:2)"]["status"] == "GREW"
    assert big_frames["app.big.rest (big.py:3)"]["status"] == "SHRANK"

    small_frames = {fc["frame"]: fc for fc in by_route["GET /small"]["frameChanges"]}
    assert small_frames["app.small.one (small.py:1)"]["status"] == "GREW"
    assert small_frames["app.small.rest (small.py:2)"]["status"] == "SHRANK"


def test_empty_and_non_completed_baselines() -> None:
    completed = _report([_route("GET /items", samples=20, hot_frames=[_frame("app.items.list (items.py:10)", 20)])])
    empty_completed = _report([], started_at=1_000, ends_at=31_000, finished_at=31_000)

    assert compare_profiles(completed, None) is None
    assert compare_profiles(None, completed) is None
    assert compare_profiles(completed, _report([], state="IDLE")) is None
    assert compare_profiles(completed, _report([], state="RUNNING")) is None
    assert compare_profiles(_report([], state="FAILED"), empty_completed) is None

    from_empty = compare_profiles(completed, empty_completed)
    assert from_empty is not None
    assert from_empty["baselineCpuSamples"] == 0
    assert from_empty["deltaCpuSamples"] == 20
    assert len(from_empty["routes"]) == 1
    row = from_empty["routes"][0]
    assert row["status"] == "NEW"
    assert row["baselineCpuShare"] == 0.0
    assert row["currentCpuShare"] == 100.0
    assert row["deltaCpuShare"] == 100.0
    assert row["frameChanges"][0]["status"] == "NEW"
    assert row["frameChanges"][0]["baselineShare"] == 0.0
    assert row["frameChanges"][0]["currentShare"] == 100.0

    both_empty = compare_profiles(_report([]), empty_completed)
    assert both_empty is not None
    assert both_empty["routes"] == []
    assert both_empty["routesOmitted"] == 0
    assert both_empty["deltaCpuSamples"] == 0


def test_route_in_only_one_report_and_not_retained_excluded() -> None:
    baseline = _report(
        [
            _route("GET /gone", samples=15, hot_frames=[_frame("app.gone.run (gone.py:5)", 15)]),
            _route(NOT_RETAINED, samples=10),
        ]
    )
    current = _report(
        [
            _route("GET /fresh", samples=25, hot_frames=[_frame("app.fresh.run (fresh.py:9)", 25)]),
            _route(NOT_RETAINED, samples=5),
        ]
    )

    cmp = compare_profiles(current, baseline)
    assert cmp is not None
    by_route = {row["route"]: row for row in cmp["routes"]}
    assert NOT_RETAINED not in by_route
    assert "GET /fresh" in by_route
    assert by_route["GET /fresh"]["status"] == "NEW"
    assert by_route["GET /fresh"]["baselineRequests"] == 0
    assert by_route["GET /fresh"]["currentRequests"] == 1
    assert by_route["GET /fresh"]["currentCpuShare"] == 83.3  # 25 / (25 + 5)
    assert by_route["GET /fresh"]["frameChanges"][0]["status"] == "NEW"
    assert by_route["GET /gone"]["status"] == "GONE"
    assert by_route["GET /gone"]["currentRequests"] == 0
    assert by_route["GET /gone"]["baselineCpuShare"] == 60.0  # 15 / (15 + 10)
    assert by_route["GET /gone"]["frameChanges"][0]["status"] == "GONE"


def test_outside_samples_count_in_totals_but_not_in_route_share_denominator() -> None:
    baseline = _report([_route("GET /a", samples=20), _route("GET /b", samples=20)], outside_samples=60)
    current = _report([_route("GET /a", samples=20), _route("GET /b", samples=20)], outside_samples=160)

    cmp = compare_profiles(current, baseline)
    assert cmp is not None
    assert cmp["baselineCpuSamples"] == 100
    assert cmp["deltaCpuSamples"] == 100
    by_route = {row["route"]: row for row in cmp["routes"]}
    assert by_route["GET /a"]["baselineCpuShare"] == 50.0
    assert by_route["GET /a"]["currentCpuShare"] == 50.0
    assert by_route["GET /a"]["deltaCpuShare"] == 0.0
    assert by_route["GET /a"]["status"] == "UNCHANGED"

    # All samples outside requests must not divide by zero.
    all_outside_base = _report([], cpu_samples=50, outside_samples=50)
    all_outside_curr = _report([_route("GET /only", samples=0)], cpu_samples=40, outside_samples=40)
    zero_cmp = compare_profiles(all_outside_curr, all_outside_base)
    assert zero_cmp is not None
    assert zero_cmp["routes"][0]["baselineCpuShare"] == 0.0
    assert zero_cmp["routes"][0]["currentCpuShare"] == 0.0


def test_cut_lists_500_routes_64_frames_20_display_routes_and_6_frame_changes() -> None:
    # 505 routes in baseline -> routes beyond 500 drop; truncated baseline marks missing routes UNCHANGED.
    base_routes = [_route(f"GET /r/{i:03d}", samples=1000 - i) for i in range(MAX_COMPARED_ROUTES + 5)]
    curr_routes = [*base_routes[:10], _route("GET /maybe-new", samples=200)]
    cmp_500 = compare_profiles(_report(curr_routes), _report(base_routes))
    assert cmp_500 is not None
    assert len(cmp_500["routes"]) == MAX_ROUTES
    assert cmp_500["routesOmitted"] == MAX_COMPARED_ROUTES + 1 - MAX_ROUTES

    maybe_new = compare_profiles(_report(curr_routes), _report(base_routes), query="/maybe-new")
    assert maybe_new is not None
    assert len(maybe_new["routes"]) == 1
    assert maybe_new["routes"][0]["status"] == "UNCHANGED"
    assert maybe_new["routesOmitted"] == 0

    lims = comparison_limitations(_report(curr_routes), _report(base_routes), routes_shown=True)
    assert ROUTES_TRUNCATED_LIMITATION in lims
    assert "500" in ROUTES_TRUNCATED_LIMITATION
    assert ROUTES_TRUNCATED_LIMITATION not in comparison_limitations(
        _report(curr_routes), _report(base_routes), routes_shown=False
    )

    # Pre-cut baseline with routesOmitted > 0 also treats routes missing from baseline as UNCHANGED,
    # and emits the omission note without claiming more than 500 routes were sampled.
    pre_cut_curr = _report([_route("GET /only-in-current", samples=30)])
    pre_cut_base = _report([_route("GET /top-1", samples=50)], routes_omitted=5)
    pre_cut = compare_profiles(pre_cut_curr, pre_cut_base)
    assert pre_cut is not None
    pre_cut_by_route = {row["route"]: row for row in pre_cut["routes"]}
    assert pre_cut_by_route["GET /only-in-current"]["status"] == "UNCHANGED"
    pre_cut_lims = comparison_limitations(pre_cut_curr, pre_cut_base, routes_shown=True)
    assert ROUTES_OMITTED_LIMITATION in pre_cut_lims
    assert ROUTES_TRUNCATED_LIMITATION not in pre_cut_lims

    # 64 frames per route cap: baseline has 70 frames -> frame only in current is skipped, shared frames still diff,
    # and output frameChanges is capped at 6.
    base_frames = [_frame(f"app.mod.f_{i:02d} (mod.py:{i + 1})", 200 - i) for i in range(MAX_DIFF_FRAMES_PER_ROUTE + 6)]
    curr_frames = [
        *[_frame(f"app.mod.f_{i:02d} (mod.py:{i + 1})", 250 - i) for i in range(10)],
        *base_frames[10:MAX_DIFF_FRAMES_PER_ROUTE],
        _frame("app.mod.maybe_new (mod.py:999)", 100),
    ]
    base_route_samples = sum(int(f["samples"]) for f in base_frames)
    curr_route_samples = sum(int(f["samples"]) for f in curr_frames)
    frame_cmp = compare_profiles(
        _report([_route("GET /hot", samples=curr_route_samples, hot_frames=curr_frames)]),
        _report([_route("GET /hot", samples=base_route_samples, hot_frames=base_frames)]),
    )
    assert frame_cmp is not None
    changes = frame_cmp["routes"][0]["frameChanges"]
    assert len(changes) == MAX_FRAME_CHANGES
    assert all(fc["frame"] != "app.mod.maybe_new (mod.py:999)" for fc in changes)
    assert all(fc["status"] == "GREW" for fc in changes)


def test_equal_sample_counts_at_route_and_frame_levels() -> None:
    baseline = _report(
        [
            _route(
                "GET /steady",
                samples=20,
                hot_frames=[
                    _frame("app.steady.same (steady.py:1)", 10),
                    _frame("app.steady.other (steady.py:2)", 10),
                ],
            ),
            _route("GET /shrinking-peer", samples=20),
        ]
    )
    # GET /steady keeps 20 samples, but peer drops to 0 so /steady share rises 50% -> 100% (GREW).
    # Inside /steady, app.steady.same keeps 10 samples while route drops to 10 in second check -> share 50% -> 100%.
    grew_share = compare_profiles(
        _report(
            [
                _route(
                    "GET /steady",
                    samples=20,
                    hot_frames=[
                        _frame("app.steady.same (steady.py:1)", 10),
                        _frame("app.steady.other (steady.py:2)", 10),
                    ],
                ),
            ]
        ),
        baseline,
    )
    assert grew_share is not None
    grew_routes = {row["route"]: row for row in grew_share["routes"]}
    assert "GET /steady" in grew_routes
    steady_row = grew_routes["GET /steady"]
    assert steady_row["deltaCpuSamples"] == 0
    assert steady_row["deltaCpuShare"] == 50.0
    assert steady_row["status"] == "GREW"
    assert steady_row["frameChanges"] == []

    # Equal route counts with shrinking share -> SHRANK.
    shrank_share = compare_profiles(
        _report([_route("GET /steady", samples=20), _route("GET /shrinking-peer", samples=60)]),
        baseline,
    )
    assert shrank_share is not None
    steady_shrank = {row["route"]: row for row in shrank_share["routes"]}["GET /steady"]
    assert steady_shrank["deltaCpuSamples"] == 0
    assert steady_shrank["deltaCpuShare"] == -25.0
    assert steady_shrank["status"] == "SHRANK"

    # Equal frame counts with share shift -> GREW when dShare > 0, SHRANK when dShare < 0.
    frame_base = _report(
        [
            _route(
                "GET /f",
                samples=20,
                hot_frames=[_frame("app.f.keep (f.py:1)", 10), _frame("app.f.peer (f.py:2)", 10)],
            )
        ]
    )
    frame_grew = compare_profiles(
        _report([_route("GET /f", samples=10, hot_frames=[_frame("app.f.keep (f.py:1)", 10)])]),
        frame_base,
    )
    assert frame_grew is not None
    keep_grew = {fc["frame"]: fc for fc in frame_grew["routes"][0]["frameChanges"]}["app.f.keep (f.py:1)"]
    assert keep_grew["deltaSamples"] == 0
    assert keep_grew["deltaShare"] == 50.0
    assert keep_grew["status"] == "GREW"

    frame_shrank = compare_profiles(
        _report(
            [
                _route(
                    "GET /f",
                    samples=40,
                    hot_frames=[_frame("app.f.keep (f.py:1)", 10), _frame("app.f.peer (f.py:2)", 30)],
                )
            ]
        ),
        frame_base,
    )
    assert frame_shrank is not None
    keep_shrank = {fc["frame"]: fc for fc in frame_shrank["routes"][0]["frameChanges"]}["app.f.keep (f.py:1)"]
    assert keep_shrank["deltaSamples"] == 0
    assert keep_shrank["deltaShare"] == -25.0
    assert keep_shrank["status"] == "SHRANK"


def test_sessions_of_different_length_are_compared_by_share_not_by_count() -> None:
    # 10 s baseline vs 60 s current with identical route & frame proportions (6x raw counts).
    short_baseline = _report(
        [
            _route(
                "GET /a",
                requests=10,
                samples=50,
                hot_frames=[_frame("app.a.work (a.py:10)", 25), _frame("app.a.format (a.py:30)", 25)],
            ),
            _route("GET /b", requests=10, samples=50),
        ],
        started_at=0,
        ends_at=10_000,
        finished_at=10_000,
        max_duration_seconds=10,
    )
    long_proportional = _report(
        [
            _route(
                "GET /a",
                requests=60,
                samples=300,
                hot_frames=[_frame("app.a.work (a.py:10)", 150), _frame("app.a.format (a.py:30)", 150)],
            ),
            _route("GET /b", requests=60, samples=300),
        ],
        started_at=20_000,
        ends_at=80_000,
        finished_at=80_000,
        max_duration_seconds=60,
    )

    same_mix = compare_profiles(long_proportional, short_baseline)
    assert same_mix is not None
    by_route = {row["route"]: row for row in same_mix["routes"]}
    assert "GET /a" in by_route
    assert by_route["GET /a"]["deltaCpuSamples"] == 250
    assert by_route["GET /a"]["deltaCpuShare"] == 0.0
    assert by_route["GET /a"]["status"] == "UNCHANGED"
    assert by_route["GET /a"]["frameChanges"] == []
    assert by_route["GET /b"]["status"] == "UNCHANGED"

    # When share drops on a longer session even though raw sample counts rose, status must be SHRANK, not GREW.
    long_shifted = _report(
        [
            _route(
                "GET /a",
                requests=40,
                samples=180,  # 30.0% share (down from 50.0%), despite +130 raw samples
                hot_frames=[
                    _frame("app.a.work (a.py:10)", 54),  # 30.0% (down from 50.0%), despite +29 samples
                    _frame("app.a.format (a.py:30)", 126),  # 70.0% (up from 50.0%)
                ],
            ),
            _route("GET /b", requests=80, samples=420),  # 70.0% share (up from 50.0%)
        ],
        started_at=20_000,
        ends_at=80_000,
        finished_at=80_000,
        max_duration_seconds=60,
    )

    shifted = compare_profiles(long_shifted, short_baseline)
    assert shifted is not None
    shifted_routes = {row["route"]: row for row in shifted["routes"]}
    assert shifted_routes["GET /a"]["status"] == "SHRANK"
    assert shifted_routes["GET /a"]["deltaCpuShare"] == -20.0
    assert shifted_routes["GET /b"]["status"] == "GREW"
    assert shifted_routes["GET /b"]["deltaCpuShare"] == 20.0

    a_frames = {fc["frame"]: fc for fc in shifted_routes["GET /a"]["frameChanges"]}
    assert a_frames["app.a.work (a.py:10)"]["status"] == "SHRANK"
    assert a_frames["app.a.format (a.py:30)"]["status"] == "GREW"

    # Same maxDurationSeconds (30 s), baseline stopped early at 10 s vs full 30 s current -> compared by share.
    stopped_early = _report(
        [_route("GET /a", samples=40), _route("GET /b", samples=40)],
        started_at=0,
        ends_at=30_000,
        finished_at=10_000,
        max_duration_seconds=30,
    )
    full_run = _report(
        [_route("GET /a", samples=120), _route("GET /b", samples=120)],
        started_at=40_000,
        ends_at=70_000,
        finished_at=70_080,
        max_duration_seconds=30,
    )
    early_cmp = compare_profiles(full_run, stopped_early)
    assert early_cmp is not None
    early_routes = {row["route"]: row for row in early_cmp["routes"]}
    assert early_routes["GET /a"]["status"] == "UNCHANGED"
    assert early_routes["GET /b"]["status"] == "UNCHANGED"


def test_moved_line_is_compared_by_module_and_function_not_as_a_new_frame() -> None:
    assert frame_identity("app.orders.OrderService.price (orders.py:42)") == "app.orders.OrderService.price"
    assert frame_identity("app.orders.OrderService.price (orders.py:77)") == "app.orders.OrderService.price"
    assert frame_identity("app.orders.price:42") == "app.orders.price"
    assert frame_identity("app.orders:price:42") == "app.orders:price"
    assert frame_identity("app.orders.price (orders.py:10)") != frame_identity("app.billing.price (billing.py:10)")

    baseline = _report(
        [
            _route(
                "GET /orders",
                samples=40,
                hot_frames=[
                    _frame("app.orders.price (orders.py:42)", 20),
                    _frame("app.orders.load (orders.py:10)", 20),
                ],
            )
        ]
    )
    # Line moved from 42 to 58 with identical samples -> not a NEW or GONE frame.
    moved_same = _report(
        [
            _route(
                "GET /orders",
                samples=40,
                hot_frames=[
                    _frame("app.orders.price (orders.py:58)", 20),
                    _frame("app.orders.load (orders.py:10)", 20),
                ],
            )
        ]
    )
    cmp_same = compare_profiles(moved_same, baseline)
    assert cmp_same is not None
    assert cmp_same["routes"][0]["frameChanges"] == []

    # Line moved from 42 to 58 AND grew from 20 -> 35 -> single GREW change carrying current line, never NEW+GONE.
    moved_grew = _report(
        [
            _route(
                "GET /orders",
                samples=55,
                hot_frames=[
                    _frame("app.orders.price (orders.py:58)", 30),
                    _frame("app.orders.price (orders.py:61)", 5),
                    _frame("app.orders.load (orders.py:10)", 20),
                ],
            )
        ]
    )
    cmp_grew = compare_profiles(moved_grew, baseline)
    assert cmp_grew is not None
    changes = {fc["frame"]: fc for fc in cmp_grew["routes"][0]["frameChanges"]}
    assert "app.orders.price (orders.py:58)" in changes
    price_diff = changes["app.orders.price (orders.py:58)"]
    assert price_diff["status"] == "GREW"
    assert price_diff["baselineSamples"] == 20
    assert price_diff["currentSamples"] == 35
    assert price_diff["deltaSamples"] == 15
    assert all(fc["status"] not in ("NEW", "GONE") for fc in changes.values())


def test_metadata_only_exposure_hides_frames_in_comparison() -> None:
    baseline = _report([_route("GET /secret", samples=10, hot_frames=[_frame("app.secret.run (secret.py:5)", 10)])])
    current = _report([_route("GET /secret", samples=30, hot_frames=[_frame("app.secret.run (secret.py:5)", 30)])])

    cmp = compare_profiles(current, baseline, frames_shown=False)
    assert cmp is not None
    assert len(cmp["routes"]) == 1
    assert cmp["routes"][0]["frameChanges"] == []

    by_hidden_frame = compare_profiles(current, baseline, frames_shown=False, query="secret.py")
    assert by_hidden_frame is not None
    assert by_hidden_frame["routes"] == []


def test_pin_without_finished_session_and_in_memory_reload_limitation() -> None:
    expected = "Complete a Profile resources session before pinning it as a baseline."
    assert expected == PIN_WITHOUT_SESSION_REASON
    assert pin_baseline_error(None) == expected
    assert pin_baseline_error(_report([], state="IDLE")) == expected
    assert pin_baseline_error(_report([], state="RUNNING")) == expected
    assert pin_baseline_error(_report([], state="FAILED")) == expected
    assert pin_baseline_error(_report([], state="UNAVAILABLE")) == expected
    assert pin_baseline_error(_report([], state="COMPLETED")) is None

    done = _report([_route("GET /a", samples=10)])
    assert comparison_limitations(done, None) == []
    lims = comparison_limitations(done, done)
    assert IN_MEMORY_BASELINE_LIMITATION in lims
    assert "memory" in IN_MEMORY_BASELINE_LIMITATION.lower()
    assert "--reload" in IN_MEMORY_BASELINE_LIMITATION
    for text in (
        PIN_WITHOUT_SESSION_REASON,
        ROUTES_TRUNCATED_LIMITATION,
        ROUTES_OMITTED_LIMITATION,
        IN_MEMORY_BASELINE_LIMITATION,
    ):
        assert "cpu time" not in text.lower()


def test_unsupported_pinning_zeros_from_floor_shape_stay_null_in_comparison() -> None:
    baseline = _report(
        [_route("GET /a", samples=10, allocated_bytes=None, pinned_events=0, pinned_duration_micros=0)],
        pinning_supported=False,
        pinned_events=0,
        outside_pinned_events=0,
        pinned_duration_micros=0,
    )
    current = _report(
        [_route("GET /a", samples=20, allocated_bytes=None, pinned_events=0, pinned_duration_micros=0)],
        pinning_supported=False,
        pinned_events=0,
        outside_pinned_events=0,
        pinned_duration_micros=0,
    )

    cmp = compare_profiles(current, baseline)
    assert cmp is not None
    assert cmp["baselinePinnedEvents"] is None
    assert cmp["deltaPinnedEvents"] is None
    assert cmp["baselinePinnedDurationMicros"] is None
    assert cmp["deltaPinnedDurationMicros"] is None
    row = cmp["routes"][0]
    assert row["baselineAllocatedBytes"] is None
    assert row["currentAllocatedBytes"] is None
    assert row["deltaAllocatedBytes"] is None
    assert row["baselinePinnedEvents"] is None
    assert row["currentPinnedEvents"] is None
    assert row["deltaPinnedEvents"] is None
    assert row["baselinePinnedDurationMicros"] is None
    assert row["currentPinnedDurationMicros"] is None
    assert row["deltaPinnedDurationMicros"] is None


@pytest.mark.parametrize(
    ("base_samples", "curr_samples", "expected_delta_share"),
    [
        (1, 1, 0.0),  # avoids -0.0
        (0, 1, 0.3),  # 1/400 = 0.25 -> Java Math.round half-up gives 0.3
    ],
)
def test_share_rounding_matches_bootui_round1_without_negative_zero(
    base_samples: int,
    curr_samples: int,
    expected_delta_share: float,
) -> None:
    baseline = _report([_route("GET /x", samples=base_samples), _route("GET /rest", samples=400 - base_samples)])
    current = _report([_route("GET /x", samples=curr_samples), _route("GET /rest", samples=400 - curr_samples)])

    cmp = compare_profiles(current, baseline)
    assert cmp is not None
    by_route = {r["route"]: r for r in cmp["routes"]}
    assert "GET /x" in by_route
    row = by_route["GET /x"]
    assert row["deltaCpuShare"] == expected_delta_share
    assert str(row["deltaCpuShare"]) != "-0.0"
