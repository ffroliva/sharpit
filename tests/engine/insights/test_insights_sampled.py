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
