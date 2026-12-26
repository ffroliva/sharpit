"""What the insights read of a request that the sampler left out and that was kept for how it ended.

BootUI's ``InsightsSnapshot`` leaves such a request out of every observation that reads the work of a request, because
its routine work was never recorded, and keeps it for those that read failures (``byRouteIncludingTailRescued``).
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.insights.test_insights_pool_demand import MS, QUIET, Row, connection, spent, timeout
from tests.engine.insights.test_pool_sizing import INSUFFICIENT, Sizing

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.route_totals import RouteTotal, RouteTotalsSnapshot
from sharpit.engine.collectors.insights.requests import route_total
from sharpit.engine.collectors.insights.snapshot import Snapshot


class Sampled(Sizing):
    """A run in which the sampler left requests out: ``left_out`` keeps one, as a failed or a slow one is."""

    def left_out(self, route: str, *children: Row, status: int = 200, took_ms: int = 30, thread: str = "t") -> str:
        if self.journal.sampler is None:
            self.journal.sampler = RequestSampler(SamplingSettings(True, 10, 5, 2))
        self.journal.sampler.unsampled += 1
        self.requests += 1
        request_id = f"r{self.requests}"
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        method, _, template = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, template, None, 0, took_ms * MS, sampled=False)
        self.journal.offer({**http_event(info, [], MS, status, template), "thread": thread})
        return request_id

    def routine(self, route: str, times: int) -> None:
        """Requests that sampling left out and that nothing kept: each only counts for its route."""
        if self.journal.sampler is None:
            self.journal.sampler = RequestSampler(SamplingSettings(True, 10, 5, 2))
        method, _, template = route.partition(" ")
        for _ in range(times):
            self.journal.sampler.unsampled += 1
            self.journal.count_unsampled(method, template, 200, MS, 1, False)

    def of_kind(self, kind: str) -> list[Row]:
        return [row for row in self.service().report()["observations"] if row["kind"] == kind]

    def reason(self, kind: str) -> str:
        return next(check for check in self.service().report()["checks"] if check["kind"] == kind)["reason"] or ""


def _busy(run: Sampled, times: int = 20) -> None:
    for n in range(times):
        run.request("GET /items", spent("sql", n * 40, 28))


def test_the_time_of_a_route_is_broken_down_over_its_sampled_requests() -> None:
    sampled, mixed = Sampled(), Sampled()
    for run in (sampled, mixed):
        _busy(run)
    for _ in range(30):
        mixed.left_out("GET /items", took_ms=900)
    expected = sampled.of_kind("route-time-breakdown")
    assert len(expected) == 1
    assert mixed.of_kind("route-time-breakdown") == expected


def test_a_route_with_no_sampled_request_has_no_time_breakdown() -> None:
    run = Sampled()
    for _ in range(30):
        run.left_out("GET /items", took_ms=900)
    assert run.of_kind("route-time-breakdown") == []
    assert run.service().report()["window"]["requests"] == 30


def test_the_owner_of_a_left_out_request_counts_as_exercised_while_its_event_is_stored() -> None:
    run = Sampled()
    info = RequestInfo("r1", "ctx", "GET", "/a/", None, 0, 30 * MS, sampled=False)
    run.journal.offer({**http_event(info, [], MS, 307, "/a"), "routeTemplate": None})
    assert list(run.service().report()["exercisedOwnerCounts"].values()) == [1]


def test_a_request_without_its_connections_is_not_said_to_have_had_none() -> None:
    run = Sampled()
    run.request("GET /items", connection(0, 5))
    run.left_out("GET /items", took_ms=900)
    assert "no observed logical connection" not in run.reason("connections-per-request")


def _raised(epoch_ms: int = 1) -> Row:
    return {
        "source": "exception", "epochMillis": epoch_ms, "traceId": None, "exceptionClass": "app.OutOfStock",
        "types": ["app.OutOfStock"], "location": "app.py:1", "groupId": "g1", "message": "none left",
    }  # fmt: skip


def test_the_failure_of_a_left_out_request_is_an_exception_hotspot() -> None:
    run = Sampled()
    kept = [run.left_out("GET /items", _raised(), status=500) for _ in range(3)]
    rows = run.of_kind("exception-hotspots")
    assert len(rows) == 1
    assert set(rows[0]["exemplarRequestIds"]) <= set(kept)


def test_an_error_behind_a_successful_answer_of_a_left_out_request_is_found() -> None:
    run = Sampled()
    run.left_out("GET /items", _raised())
    assert [row["affected"] for row in run.of_kind("errors-behind-2xx")] == [1]


def _warned() -> Row:
    return {
        "source": "log", "epochMillis": 1, "traceId": None, "level": "ERROR", "logger": "sqlalchemy.pool",
        "template": "Something went wrong", "thread": "t", "exceptionClass": None,
    }  # fmt: skip


def test_the_framework_error_of_a_left_out_request_is_found() -> None:
    run = Sampled()
    run.left_out("GET /items", _warned(), status=500)
    assert [row["affected"] for row in run.of_kind("framework-warnings-by-route")] == [1]


def test_the_server_log_line_of_a_left_out_request_that_failed_is_explained_by_it() -> None:
    run = Sampled()
    run.left_out("GET /items", _raised(), status=500)
    line = {
        **_warned(),
        "logger": "uvicorn.error",
        "template": "Exception in ASGI application\n",
        "exceptionClass": "app.OutOfStock",
    }
    run.offer({**line, "epochMillis": 40})
    assert [row["subject"] for row in run.of_kind("framework-warnings-by-route")] == []


OF_ALL = "at least 3 of 203 requests"
UNKNOWN = "at least 3 {}requests (request sampling left others out, so their total is not known)"


@pytest.mark.parametrize("lost", [False, True], ids=["complete", "crossed-a-clear"])
@pytest.mark.parametrize(
    ("kind", "child", "status", "sentence", "eligible", "unknown"),
    [
        ("exception-hotspots", _raised(), 500, OF_ALL, 203, UNKNOWN.format("")),
        ("framework-warnings-by-route", _warned(), 500, OF_ALL, 203, UNKNOWN.format("")),
        # the totals of a route do not count its 2xx answers
        ("errors-behind-2xx", _raised(), 200, UNKNOWN.format("successful "), None, UNKNOWN.format("successful ")),
        ("pool-demand", timeout(), 500, "At least 3 checkouts timed out", None, "At least 3 checkouts timed out"),
    ],
)
def test_a_share_is_not_taken_over_the_kept_requests_only(
    kind: str, child: Row, status: int, sentence: str, eligible: int | None, unknown: str, lost: bool
) -> None:
    run = Sampled(QUIET)
    run.routine("GET /items", 200)
    if lost:
        run.journal.discard()  # the requests below began before it: the totals leave them out
    for _ in range(3):
        run.left_out("GET /items", {**child}, status=status)
    row = run.of_kind(kind)[0]
    assert (unknown if lost else sentence) in row["sentence"]
    assert row["eligible"] == (None if lost else eligible)
    assert row["affected"] == 3


def test_the_demand_on_a_pool_says_that_routine_checkouts_were_left_out() -> None:
    run = Sampled(QUIET)
    run.routine("GET /items", 200)
    run.left_out("GET /items", timeout(), status=500)
    row = run.of_kind("pool-demand")[0]
    said = "Request sampling left out 201 requests, whose routine checkouts are not in these figures."
    assert said in row["limitations"]


def _totals(**changes: Any) -> RouteTotalsSnapshot:
    row = RouteTotal("GET /items", True, 203, 0, 0, 0, 0)
    return RouteTotalsSnapshot((row,), 0, None, 0)._replace(**changes)


@pytest.mark.parametrize(
    ("totals", "horizon", "dropped", "total"),
    [
        (_totals(), None, 0, 203),
        (_totals(since=50), 50, 0, 203),
        (_totals(since=50), 60, 0, None),
        (_totals(since=100), None, 0, None),
        (_totals(), 60, 0, None),
        (_totals(), None, 1, None),
        (_totals(overflow=1), None, 0, None),
        (_totals(routes=()), None, 0, None),
        (None, None, 0, None),
    ],
    ids=[
        "complete",
        "clear",
        "loss-after-clear",
        "request-across-clear",
        "loss",
        "dropped",
        "overflow",
        "route-not-counted",
        "no-totals",
    ],
)
def test_the_total_of_a_route_is_known_only_when_the_totals_cover_the_window(
    totals: RouteTotalsSnapshot | None, horizon: int | None, dropped: int, total: int | None
) -> None:
    kept = {"requestId": "r1", "route": "GET /items", "epochMillis": 100}
    status = {"unsampledRequests": 200, "dropped": {"http": dropped}}
    snapshot = Snapshot(status, {"http": (kept,)}, loss_horizon=horizon, route_totals=totals)
    requests = snapshot.request_index.all_requests
    assert route_total(snapshot, "GET /items", requests) == total


def test_a_client_error_is_not_on_every_request_when_the_others_were_left_out() -> None:
    run = Sampled()
    run.routine("GET /items", 200)
    for _ in range(12):
        run.left_out("GET /items", _raised(), status=404)
    assert [row["listed"] for row in run.of_kind("exception-hotspots") if row["subject"] == "GET /items"] == [False]


def test_a_route_none_of_whose_requests_was_left_out_has_an_exact_share() -> None:
    run = Sampled()
    run.routine("GET /others", 200)
    run.request("GET /items", _raised())
    run.request("GET /items")
    row = run.of_kind("errors-behind-2xx")[0]
    assert "in 1 of 2 successful requests" in row["sentence"]
    assert row["eligible"] == 2


# --- pool sizing -----------------------------------------------------------------------------------------------------

NOT_SAMPLED = "Request sampling left out 1 request, whose routine checkouts are not in these figures."


def test_a_pool_whose_checkouts_were_partly_left_out_is_incomplete() -> None:
    run = Sampled(QUIET)
    run.use(25)
    complete = run.pool()
    run.left_out("GET /items", took_ms=900)
    pool = run.pool()
    assert (complete["observed"]["staleOrIncomplete"], pool["observed"]["staleOrIncomplete"]) == (False, True)
    assert (NOT_SAMPLED in complete["limitations"], NOT_SAMPLED in pool["limitations"]) == (False, True)


@pytest.mark.parametrize("key", ["p99ActiveConnections", "meanActiveConnections"])
def test_the_connections_in_use_are_unknown_when_checkouts_were_left_out(key: str) -> None:
    run = Sampled(QUIET)
    run.use(25)
    assert run.pool()["observed"][key] is not None
    run.left_out("GET /items", took_ms=900)
    assert run.pool()["observed"][key] is None


def test_a_checkout_that_was_kept_because_it_was_slow_is_no_sample_of_the_traffic() -> None:
    run = Sampled(QUIET)
    run.use(19)
    run.left_out("GET /items", {**connection(900, 800), "failedOrSlow": True, "statements": None}, took_ms=900)
    pool = run.pool()
    assert pool["observed"]["completedCheckouts"] == 19
    assert pool["status"] == INSUFFICIENT


def test_the_timeout_of_a_left_out_request_still_counts() -> None:
    run = Sampled(QUIET)
    run.use(25)
    run.left_out("GET /items", timeout(), status=500)
    limitations: list[Any] = run.pool()["limitations"]
    assert any("1 checkout of this process timed out" in text for text in limitations)
