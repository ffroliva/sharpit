"""What one decision of the request sampler costs: below the threshold, which every request pays, and at ten times the
threshold, where most requests are left out. The clock is injected, so the machine's speed does not choose the branch.
How to read a failure: docs/development/overhead-budgets.md."""

from __future__ import annotations

import time

import pytest
from tests.overhead import check_budget, paired

from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings

DECISION_BUDGET = 10_000  # ns
ROUNDS, DECISIONS = 50, 1_000
PATH = "/api/v1/owners/987654/pets/42"
TWELVE = "/segment" * 12


class _Never:
    def sample(self, method: str, path: str) -> bool:
        return bool(method and path)


class _Steady:
    """A clock that moves by ``step`` ns each time it is read: ``10**9 / step`` requests a second."""

    def __init__(self, step: int) -> None:
        self.now, self.step = 0, step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


def _round(sampler: RequestSampler | _Never, path: str) -> float:
    started = time.perf_counter_ns()
    for _ in range(DECISIONS):
        sampler.sample("GET", path)
    return (time.perf_counter_ns() - started) / DECISIONS


@pytest.mark.parametrize(("per_second", "sheds"), [(50, False), (1_000, True)], ids=["below", "ten-times-above"])
def test_request_sampler_decision_budget(per_second: int, sheds: bool) -> None:
    sampler = RequestSampler(SamplingSettings(True, 100, 50, 5), _Steady(1_000_000_000 // per_second))
    result = paired(lambda: _round(_Never(), PATH), lambda: _round(sampler, PATH), ROUNDS)
    assert sampler.active is sheds, "the wrong branch was timed"
    check_budget(f"request sampler decision at {per_second}/s", result, DECISION_BUDGET, "µs", 1000)


@pytest.mark.parametrize("path", ["/" + "a" * 100_000, "/a" * 10_000, "/" * 100_000], ids=["long", "deep", "slashes"])
def test_request_sampler_reads_a_hostile_path_as_fast_as_twelve_segments(path: str) -> None:
    """Without the cut the same paths cost tens to thousands of times as much; the fastest rounds are compared."""
    sampler = RequestSampler(SamplingSettings(True, 100, 50, 5), _Steady(20_000_000))
    result = paired(lambda: _round(sampler, TWELVE), lambda: _round(sampler, path), 10)
    assert min(result.on) <= 3 * min(result.off)
