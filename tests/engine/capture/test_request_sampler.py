"""The adaptive request sampler (BootUI ``AdaptiveRequestSampler``), on an injected clock."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable, Iterator
from typing import Any

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings, route_shape

MS = 1_000_000
UUIDS = ("550e8400-e29b-41d4-a716-446655440000", "123e4567-e89b-12d3-a456-426614174000")


class Clock:
    def __init__(self, now: int = 1_000 * MS) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, ns: int) -> None:
        self.now += ns


def _sampler(clock: Clock, *paths: str) -> RequestSampler:
    """100 a second, 50, 5. The key is random, so ``paths`` share a slot now and then: one where they do not."""
    while True:
        sampler = RequestSampler(SamplingSettings(100, 50, 5), clock)
        if len({sampler.slot("GET", path) for path in paths}) == len(paths):
            return sampler


def _flood(sampler: RequestSampler, clock: Clock, requests: int) -> int:
    """2,000 requests a second to one route; how many were sampled."""
    sampled = 0
    for i in range(requests):
        clock.advance(MS // 2)
        sampled += sampler.sample("GET", f"/owners/{i}")
    return sampled


# ported: AdaptiveRequestSamplerTests.samplesEveryRequestAtOrBelowThresholdAndResumesFullSamplingAfterBurstSubsides
def test_every_request_at_or_below_the_threshold_is_sampled_and_again_after_a_burst() -> None:
    clock = Clock()
    sampler = _sampler(clock)
    quiet: list[bool] = []
    for i in range(100):  # 100 requests in 500 ms: at the threshold
        clock.advance(5 * MS)
        quiet.append(sampler.sample("GET", f"/owners/{i}"))
    assert quiet == [True] * 100
    assert sampler.sampled == 100
    assert sampler.unsampled == 0
    assert sampler.active is False

    burst = _flood(sampler, clock, 400)
    assert sampler.active is True
    assert sampler.unsampled > 0
    assert 8 <= burst <= 15

    clock.advance(1_500 * MS)  # past the rolling second
    after: list[bool] = []
    for i in range(20):
        clock.advance(10 * MS)
        after.append(sampler.sample("GET", f"/owners/{i}"))
    assert after == [True] * 20
    assert sampler.above_threshold is False


# ported: AdaptiveRequestSamplerTests.pacesSteadyHighTrafficNearTargetRateWithoutSecondBoundarySpikes
def test_steady_high_traffic_is_paced_near_the_target_without_a_spike_at_a_second() -> None:
    clock = Clock(10_000 * MS)
    sampler = _sampler(clock)
    _flood(sampler, clock, 2_000)
    seconds = [_flood(sampler, clock, 2_000) for _ in range(3)]
    assert min(seconds) >= 45
    assert max(seconds) <= 56
    assert 140 <= sum(seconds) <= 165


# ported: AdaptiveRequestSamplerTests.preservesPerRouteFairnessForLowTrafficEndpointsUnderFlood
def test_a_route_with_little_traffic_stays_sampled_while_another_is_flooded() -> None:
    clock = Clock(5_000 * MS)
    sampler = _sampler(clock, "/owners/1", "/vets", "/admin/health")
    vets = health = 0
    for second in range(3):
        for i in range(2_000):
            clock.advance(MS // 2)
            sampler.sample("GET", f"/owners/{second * 2_000 + i}")
            if i == 777:
                vets += sampler.sample("GET", "/vets")
            if i in (300, 900, 1500):
                health += sampler.sample("GET", "/admin/health")
    assert vets == 3
    assert health == 9


def test_the_first_request_above_the_threshold_waits_for_the_pacer() -> None:
    """What was sampled below the threshold uses up the floor of its route and holds the pacer."""
    clock = Clock()
    sampler = _sampler(clock)
    for _ in range(100):
        clock.advance(MS)
        sampler.sample("GET", "/owners")
    clock.advance(MS)
    assert sampler.sample("GET", "/owners") is False
    clock.advance(20 * MS)
    assert sampler.sample("GET", "/owners") is True


def test_the_pacer_makes_up_for_requests_that_arrive_between_two_of_its_turns() -> None:
    """A turn comes every 20 ms and a request every 3 ms: without the catch-up each turn is lost for up to 2 ms."""
    clock = Clock()
    sampler = RequestSampler(SamplingSettings(100, 50, 0), clock)
    sampled = 0
    for i in range(4_000):
        clock.advance(3 * MS)
        sampled += sampler.sample("GET", "/owners") and i >= 1_000
    assert 449 <= sampled <= 451  # 50 a second in the last nine


def test_the_pacer_is_never_held_for_more_than_a_second() -> None:
    clock = Clock(0)
    sampler = _sampler(clock)
    routes = [f"/{chr(97 + i // 26)}x{chr(97 + i % 26)}" for i in range(400)]
    for now in (900 * MS, 1_000 * MS):  # the floors of many routes at once, each of which holds the pacer 20 ms more
        clock.now = now
        for route in routes:
            sampler.sample("GET", route)
    assert sampler.sampled == 300
    clock.now = 2_000 * MS
    for _ in range(100):  # at the threshold, and past the floor of the route
        sampler.sample("GET", "/owners")
    clock.advance(20 * MS)
    assert sampler.sample("GET", "/owners") is True


def test_many_routes_within_their_floor_stay_under_the_threshold_and_the_target_together() -> None:
    clock = Clock()
    sampler = _sampler(clock)
    for i in range(300):  # one request each, within one second
        clock.advance(MS)
        sampler.sample("GET", f"/{chr(97 + i // 26)}x{chr(97 + i % 26)}")
    assert sampler.sampled == 150


# ported: AdaptiveRequestSamplerTests.normalizesParameterizedPathSegmentsWhileKeepingApiVersionsDistinct
def test_segments_that_look_like_a_parameter_share_a_slot_and_api_versions_do_not() -> None:
    sampler = _sampler(Clock())
    assert sampler.slot("GET", "/owners/1") == sampler.slot("GET", "/owners/987654")
    assert sampler.slot("GET", f"/orders/{UUIDS[0]}") == sampler.slot("GET", f"/orders/{UUIDS[1]}")
    assert sampler.slot("GET", "/owners/1?expand=pets") == sampler.slot("GET", "/owners/42")
    assert route_shape("/api/v1/orders") != route_shape("/api/v2/orders")  # the slots may meet: the key is random


@pytest.mark.parametrize(
    ("segment", "parameter"),
    [
        ("orders", False),
        ("v1", False),
        ("V10", False),
        ("v100", True),
        ("v1a", True),
        ("order-7", True),
        ("deadbeef-cafe", True),
        ("deadbee", False),  # hexadecimal, but shorter than 8 characters
        ("decadent", False),
        ("\u0661\u0662", False),  # digits of another script are text, as in BootUI
    ],
)
def test_which_segments_look_like_a_parameter(segment: str, parameter: bool) -> None:
    # BootUI: AdaptiveRequestSampler.looksLikeParameterSegment
    assert route_shape(f"/a/{segment}/b") == ("a/{}/b" if parameter else f"a/{segment}/b")


def test_empty_segments_do_not_change_the_route() -> None:
    assert route_shape("//owners///1/") == "owners/{}"


# ported: AdaptiveRequestSamplerTests.disabledSamplerAlwaysSamplesEverything
def test_a_disabled_sampler_samples_everything() -> None:
    journal = RuntimeJournal(sampler=None)
    decisions = [journal.sample_request("GET", f"/owners/{i}") for i in range(1_000)]
    status = journal.status()
    assert decisions == [True] * 1_000
    assert status["sampledRequests"] == 0
    assert status["unsampledRequests"] == 0
    assert status["adaptiveSamplingActive"] is False
    assert status["samplingThresholdPerSecond"] == 0


@pytest.mark.parametrize(
    ("given", "kept"),
    [((0, 50, 5), (1, 1, 1)), ((10, 50, 5), (10, 10, 5)), ((100, 0, 5), (100, 1, 1)), ((100, 50, -1), (100, 50, 0))],
)
def test_settings_are_clamped_to_each_other(given: tuple[int, int, int], kept: tuple[int, int, int]) -> None:
    # BootUI: the constructor of RequestSamplingSettings
    settings = SamplingSettings(*given)
    shown = (settings.threshold_per_second, settings.target_per_second, settings.per_route_floor_per_second)
    assert shown == kept


class _OneSlotPerRoute(RequestSampler):
    def slot(self, method: str, path: str) -> int:
        return ord(path[-1])


def _decisions(settings: SamplingSettings, origin_ms: int, arrivals: Iterable[tuple[int, str]]) -> str:
    clock = Clock(origin_ms * MS)
    sampler = _OneSlotPerRoute(settings, clock)
    decisions = ""
    for at_ms, route in arrivals:
        clock.now = at_ms * MS
        decisions += "01"[sampler.sample("GET", f"/{route}")]
    return decisions


def _arrivals_with_a_clock_that_goes_back() -> Iterator[tuple[int, str]]:
    now, state = 5_000, 1
    for _ in range(600):
        state = (state * 1_103_515_245 + 12_345) % 2**31
        pick = state >> 16
        now += -(pick % 1_500) if pick % 40 == 0 else pick % 1_200 if pick % 40 == 1 else pick % 16
        yield now, "abcdefgh"[state >> 28]


# the decisions of BootUI 2.8.0's compiled AdaptiveRequestSampler for these arrivals, one bit each
BOOTUI_DECISIONS = (
    "fffff00083f6800000000fffff0000000000000000000000000000000000000000000000000"
    "00000000000000000000000000000000000000000000000000206007ffffffe000000001614"
)


def test_a_clock_that_goes_back_leaves_the_decisions_of_bootui() -> None:
    """A newer window is neither replaced nor counted, and has no room for a floor; no time is before the start."""
    decisions = _decisions(SamplingSettings(20, 10, 2), 4_500, _arrivals_with_a_clock_that_goes_back())
    packed = format(int(decisions, 2), "0150x")
    assert packed == BOOTUI_DECISIONS


def test_a_clock_that_goes_back_does_not_bring_the_pacer_back() -> None:
    before = [(900, "a"), (100, "b"), (100, "d"), (100, "e"), (900, "a"), (900, "a"), (900, "a")]
    after = [(1_200, "x"), (1_200, "x"), (1_200, "x"), (1_200, "x"), (1_800, "x")]
    # BootUI 2.8.0's compiled AdaptiveRequestSampler decides the same
    assert _decisions(SamplingSettings(2, 2, 1), 0, before + after) == "111100010000"


def test_a_long_path_is_cut_before_it_is_split() -> None:
    assert len(route_shape("/" + "z" * 100_000)) <= 512


def test_segments_past_the_twelfth_are_not_read() -> None:
    twelve = "/".join("abcdefghijkl")
    assert route_shape(f"/{twelve}" + "/z" * 10_000) == twelve


def test_a_segment_past_the_twelfth_does_not_choose_the_slot() -> None:
    sampler = _sampler(Clock())
    twelve = "/x" * 12
    assert {sampler.slot("GET", f"{twelve}/{name}") for name in "abcdefgh"} == {sampler.slot("GET", twelve)}


def test_a_long_method_is_cut_before_it_chooses_the_slot() -> None:
    sampler = _sampler(Clock())
    sixteen = "M" * 16
    assert {sampler.slot(sixteen + end, "/owners") for end in "abcdefgh"} == {sampler.slot(sixteen, "/owners")}


def test_the_slots_of_two_samplers_differ_so_a_caller_cannot_choose_them() -> None:
    paths = [f"/{chr(97 + i)}{chr(97 + j)}" for i in range(8) for j in range(8)]
    first, second = (RequestSampler(SamplingSettings(), Clock()) for _ in range(2))
    assert [first.slot("GET", p) for p in paths] != [second.slot("GET", p) for p in paths]


def test_a_slot_is_one_of_the_256() -> None:
    sampler = RequestSampler(SamplingSettings(), Clock())
    slots = {sampler.slot(method, f"/{i:x}x") for method in ("GET", "POST") for i in range(500)}
    assert min(slots) >= 0
    assert max(slots) < 256


@pytest.fixture
def _eager_switching() -> Iterator[None]:
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(before)


@pytest.mark.usefixtures("_eager_switching")
def test_no_request_of_four_threads_is_lost_from_the_counters() -> None:
    sampler = RequestSampler(SamplingSettings(100, 50, 5))
    kept = [0] * 4

    def work(me: int) -> None:
        for i in range(2_500):
            kept[me] += sampler.sample("GET", f"/t{me}/{i}")

    threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sampler.sampled == sum(kept)
    assert sampler.unsampled == 10_000 - sum(kept)


class _CountingLock:
    def __init__(self) -> None:
        self.taken = 0

    def __enter__(self) -> None:
        self.taken += 1

    def __exit__(self, *_: Any) -> None:
        return None


def test_the_lock_is_taken_only_above_the_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = _CountingLock()
    sampler = _sampler(Clock())
    monkeypatch.setattr(sampler, "_lock", lock)
    decisions = [sampler.sample("GET", "/owners") for _ in range(100)]
    below = lock.taken
    sampler.sample("GET", "/owners")
    assert decisions == [True] * 100
    assert below == 0
    assert lock.taken == 1


def test_currently_above_threshold_falls_back_to_false_after_load_subsides_even_when_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    sampler = _sampler(clock)
    lock = _CountingLock()
    monkeypatch.setattr(sampler, "_lock", lock)
    journal = RuntimeJournal(sampler=sampler)

    assert getattr(sampler, "currently_above_threshold", None) is False
    assert journal.status().get("samplingAboveThreshold") is False

    for i in range(10):
        clock.advance(5 * MS)
        sampler.sample("GET", f"/owners/{i}")
    assert getattr(sampler, "currently_above_threshold", None) is False
    assert journal.status().get("samplingAboveThreshold") is False
    assert lock.taken == 0

    _flood(sampler, clock, 400)
    locks_after_burst = lock.taken
    assert getattr(sampler, "currently_above_threshold", None) is True
    assert journal.status().get("samplingAboveThreshold") is True
    assert sampler.active is True
    assert sampler.unsampled > 0
    assert lock.taken == locks_after_burst

    clock.advance(1_500 * MS)  # idle past the rolling second: zero new requests arrive
    assert getattr(sampler, "currently_above_threshold", None) is False
    assert journal.status().get("samplingAboveThreshold") is False
    assert sampler.active is True  # ever-active since startup remains true
    assert sampler.unsampled > 0
    assert lock.taken == locks_after_burst

    for i in range(5):
        clock.advance(10 * MS)
        sampler.sample("GET", f"/owners/{i}")
    assert getattr(sampler, "currently_above_threshold", None) is False
    assert journal.status().get("samplingAboveThreshold") is False
    assert lock.taken == locks_after_burst
