"""``gc-inflated-latency``: pauses completing during a route's slowest requests, against its other requests."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.masking import Exposure, Masker

KIND = "gc-inflated-latency"
MS = 1_000_000


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED, unmeasured: str | None = None) -> None:
        self.journal = RuntimeJournal(sources=("http", "gc"), masker=Masker(exposure, True))
        self.service = InsightsService(
            self.journal,
            producing=lambda source: source != "gc" or unmeasured is None,
            disabled_reason=lambda source: unmeasured if source == "gc" else None,
        )
        self.requests = 0

    def request(self, route: str, ms: int, pauses: int | None = 0, *, pause_ms: int = 5, **more: Any) -> None:
        """A request of ``ms`` with ``pauses`` of 5 ms each; None: its pauses were not measured."""
        self.requests += 1
        start = self.requests * 1_000 * MS
        info = RequestInfo(f"r{self.requests}", "ctx", "GET", route, None, start, start + ms * MS)
        event: dict[str, Any] = {**http_event(info, [], start, 200, route), **more}
        if pauses is not None:
            event["gcPauses"] = pauses
        if pauses:
            event |= {"gcPauseNanos": pauses * pause_ms * MS, "gcOldestGeneration": 2}
        self.journal.offer(event)

    def report_route(self, paused: set[int], first: int = 500, first_pauses: int = 0, count: int = 10) -> None:
        self.request("/api/report", first, first_pauses)
        for i in range(1, count + 1):
            self.request("/api/report", i * 10, 1 if i in paused else 0)

    def observations(self) -> list[dict[str, Any]]:
        report: Any = self.service.report()
        return [row for row in report["observations"] if row["kind"] == KIND]

    def only(self) -> dict[str, Any]:
        found = self.observations()
        assert len(found) == 1
        return found[0]

    def detail(self) -> Any:
        return self.service.insight(str(self.only()["id"]))

    def check(self) -> dict[str, Any]:
        report: Any = self.service.report()
        return next(c for c in report["checks"] if c["kind"] == KIND)


# ported: GcObservationsTests.pausesCompletingDuringARoutesSlowestRequestsMoreOftenThanDuringItsOthersAreObserved
def test_pauses_during_the_slowest_requests_more_often_than_during_the_others_are_observed() -> None:
    run = Run()
    run.report_route({2, 7, 9, 10})  # three of the five slowest and one of the five others

    found = run.only()
    assert found["status"] == "OBSERVED"
    assert found["subject"] == "GET /api/report"
    assert found["sentence"] == (
        "A garbage-collection pause completed during 3 of `GET /api/report`'s 5 slowest requests (60 %), against 20 % "
        "of its other 5 requests; summed over those requests, the pauses overlapped them for 15 ms."
    )
    assert (found["eligible"], found["affected"]) == (5, 3)
    assert found["exemplarRequestIds"] == ["r11", "r10", "r8"]
    detail = run.detail()
    assert detail["columns"] == ["Request", "Duration (ms)", "Pauses", "Pause time (ms)", "Oldest generation"]
    assert detail["rows"][0]["cells"] == ["r11", "100", "1", "5.0", "2"]
    assert "one pause counts for every request it overlapped" in found["limitations"][0]
    assert run.check()["eligibleRequests"] == 10


# ported: GcObservationsTests.aRoutesColdFirstRequestIsNotRankedAmongItsSlowestRequests
def test_the_cold_first_request_is_not_ranked_among_the_slowest() -> None:
    run = Run()
    run.report_route({10}, first=200, first_pauses=1)
    assert run.observations() == []
    assert run.check()["eligibleRequests"] == 10


# ported: GcObservationsTests.afterAClearTheFirstRetainedRequestIsRankedBecauseNoRequestIsKnownToBeCold
def test_after_a_clear_the_first_retained_request_is_ranked() -> None:
    run = Run()
    run.request("/api/report", 5)
    run.journal.discard()
    run.requests += 4_000_000_000  # requests that start after the clear
    run.report_route({10}, first=200, first_pauses=1)
    assert len(run.observations()) == 1


def test_after_an_eviction_the_first_retained_request_is_ranked() -> None:
    run = Run()
    run.report_route({10}, first=200, first_pauses=1)
    assert run.observations() == []
    run.journal.max_events = 11
    run.request("/api/other", 1)
    run.report_route({10}, first=200, first_pauses=1)
    assert [row["subject"] for row in run.observations()] == ["GET /api/report"]


# ported: GcObservationsTests.pausesSpreadEvenlyOverARoutesRequestsAreNotObserved
def test_pauses_spread_evenly_are_not_observed() -> None:
    run = Run()
    run.report_route({1, 3, 8, 10})
    assert run.observations() == []
    assert run.check()["status"] == "EVALUATED"


# ported: GcObservationsTests.aRouteWithTooFewMeasuredRequestsIsInsufficientOnlyOncePausesRepeat
def test_too_few_measured_requests_are_insufficient_only_once_pauses_repeat() -> None:
    run = Run()
    run.report_route({3, 4}, count=4)
    run.request("/api/other", 10, 1)

    found = run.only()
    assert found["status"] == "INSUFFICIENT"
    assert found["subject"] == "GET /api/report"
    assert found["sentence"] == (
        "A pause completed during 2 of `GET /api/report`'s 4 measured requests; comparing its slowest requests with "
        "the others needs 10."
    )
    assert found["whatToCheck"] == ["Exercise the route more, then refresh."]
    assert run.detail()["rows"] == [{"cells": ["r5", "40", "1"]}, {"cells": ["r4", "30", "1"]}]


def test_one_pause_during_a_route_of_few_requests_is_routine() -> None:
    run = Run()
    run.report_route({4}, count=4)
    assert run.observations() == []


@pytest.mark.parametrize(("others", "observed"), [(1, True), (2, False)], ids=["twice", "less-than-twice"])
def test_the_share_of_the_slowest_must_be_twice_the_share_of_the_others(others: int, observed: bool) -> None:
    run = Run()
    run.report_route({9, 10, *range(1, others + 1)})
    assert bool(run.observations()) is observed


def test_one_slow_request_with_a_pause_is_not_enough() -> None:
    run = Run()
    run.report_route({10})
    assert run.observations() == []


def test_the_slowest_tenth_is_compared_once_it_is_more_than_five() -> None:
    run = Run()
    run.report_route({59, 60}, count=60)
    assert run.only()["eligible"] == 6


def test_a_request_whose_pauses_were_not_measured_is_not_counted_as_one_without() -> None:
    run = Run()
    run.report_route({3, 4}, count=4)
    for _ in range(6):
        run.request("/api/report", 5, None)
    assert run.only()["status"] == "INSUFFICIENT"
    assert run.check()["eligibleRequests"] == 4


@pytest.mark.parametrize("cut", [True, False])
def test_a_request_with_more_pauses_than_are_kept_is_a_floor(cut: bool) -> None:
    run = Run()
    run.request("/api/report", 500)
    for i in range(1, 11):
        run.request("/api/report", i * 10, 1 if i > 8 else 0, **({"gcPausesTruncated": True} if cut and i == 9 else {}))
    said = [text for text in run.only()["limitations"] if text.endswith("so their counts are a floor.")]
    assert len(said) == cut


def test_the_text_never_says_that_a_pause_caused_the_latency_and_names_what_to_change() -> None:
    run = Run()
    run.report_route({9, 10})
    found = run.only()
    advice = " ".join(found["whatToCheck"])
    said = " ".join([found["sentence"], advice, *found["limitations"]])
    assert "completed during" in found["sentence"]
    assert "caus" not in said
    assert "gc.freeze()" in advice
    assert "gc.set_threshold" in advice
    assert "long-lived objects" in advice


def test_no_pause_at_all_is_an_evaluated_check_without_a_finding() -> None:
    run = Run()
    run.report_route(set())
    assert run.observations() == []
    assert run.check()["status"] == "EVALUATED"


def test_withheld_request_ids_are_said_rather_than_read_as_no_work() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.report_route({9, 10})
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "Request ids are withheld at METADATA_ONLY exposure" in check["reason"]


def test_the_reason_the_pauses_are_not_measured_is_the_reason_of_the_check() -> None:
    run = Run(unmeasured="Not assessed here.")
    run.report_route({9, 10})
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == "Not assessed here."
