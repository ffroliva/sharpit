"""What the insights read of a request that the sampler left out and that was kept for how it ended.

BootUI's ``InsightsSnapshot`` leaves such a request out of every observation that reads the work of a request, because
its routine work was never recorded, and keeps it for those that read failures (``byRouteIncludingTailRescued``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tests.engine.insights.test_insights_pool_demand import MS, QUIET, Row, connection, spent, timeout
from tests.engine.insights.test_pool_sizing import INSUFFICIENT, Sizing

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.route_totals import RouteTotal, RouteTotalsSnapshot
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.requests import route_total
from sharpit.engine.collectors.insights.snapshot import Snapshot


class Sampled(Sizing):
    """A run in which the sampler left requests out: ``left_out`` keeps one, as a failed or a slow one is."""

    kept = 0

    def left_out(self, route: str, *children: Row, status: int = 200, took_ms: int = 30, thread: str = "t") -> str:
        if self.journal.sampler is None:
            self.journal.sampler = RequestSampler(SamplingSettings(10, 5, 2))
        self.journal.sampler.unsampled += 1
        self.kept += 1
        request_id = f"u{self.kept}"
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        method, _, template = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, template, None, 0, took_ms * MS, sampled=False)
        self.journal.offer({**http_event(info, [], MS, status, template), "thread": thread})
        return request_id

    def routine(self, route: str, times: int) -> None:
        """Requests that sampling left out and that nothing kept: each only counts for its route."""
        if self.journal.sampler is None:
            self.journal.sampler = RequestSampler(SamplingSettings(10, 5, 2))
        method, _, template = route.partition(" ")
        for _ in range(times):
            self.journal.sampler.unsampled += 1
            self.journal.count_unsampled(method, template, 200, MS, 1, False)

    def timed(self, route: str, at_ms: int, took_ms: int, *children: Row) -> None:
        """A sampled request that began at ``at_ms``, where ``request`` begins each at 0 and takes 30 ms."""
        self.requests += 1
        request_id = f"r{self.requests}"
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        method, _, template = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, template, None, at_ms * MS, (at_ms + took_ms) * MS)
        self.journal.offer(http_event(info, [], at_ms * MS, 200, template))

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


# --- every kind ------------------------------------------------------------------------------------------------------

ITEMS = "/items"


def _write(at_ms: float) -> Row:
    return spent("sql", at_ms, 1, sql="insert into items values (?)", batchSize=1, callSite="app.py:1")


def _read(at_ms: float, rows: int = 1) -> Row:
    return spent("sql", at_ms, 9, sql="select id from items where owner = ?", rowCount=rows, callSite="app.py:1")


def _model_call() -> Row:
    return {
        "source": "ai", "operation": "chat", "traceId": None, "model": "a-model", "durationNanos": 5 * MS,
        "inputTokens": 9_000, "outputTokens": 10, "finishReason": "stop", "failed": False,
    }  # fmt: skip


def _slow_once(run: Sampled, n: int) -> None:
    took_ms = {0: 350, 9: 240}.get(n, 15)
    run.timed(f"GET {ITEMS}", 1_000 * (n + 1), took_ms, *(_read(at) for at in range(0, 200, 10) if n == 9))


def _worked_after_its_response(run: Sampled, _: int) -> None:
    run.requests += 1
    request_id = f"r{run.requests}"
    run.journal.offer({**_write(40), "requestId": request_id})
    info = RequestInfo(
        request_id, "ctx", "GET", ITEMS, None, 0, 30 * MS, response_ended_ns=30 * MS, call_ended_ns=60 * MS
    )
    run.journal.offer(http_event(info, [], MS, 200, ITEMS))


def _paused_by_a_collection(run: Sampled, _: int) -> None:
    run.requests += 1
    info = RequestInfo(f"r{run.requests}", "ctx", "GET", ITEMS, None, 0, 30 * MS)
    pause = {"gcPauses": 1, "gcPauseNanos": 5 * MS, "gcOldestGeneration": 2}
    run.journal.offer({**http_event(info, [], MS, 200, ITEMS), **pause})


def _orm_work() -> Row:
    return {
        "source": "orm", "persistenceUnit": None, "statementsIncomplete": False, "statements": 4,
        "statementNanos": 20 * MS, "connectionAcquisitions": 3, "maxPoolAcquisitions": 3, "acquisitionNanos": None,
        "flushes": 1, "commitFlushes": 0, "flushNanos": 150 * MS, "partialFlushes": 3, "partialFlushNanos": 10 * MS,
        "unknownFlushes": 0, "unknownFlushNanos": 0, "dirtyEntities": 600, "entitiesInContext": 600,
        "entitiesLowerBound": True, "flushTimeline": [],
    }  # fmt: skip


def _readonly_tx(run: Sampled, _: int) -> None:
    tx: Row = {
        "source": "transaction", "rolledBack": False, "nested": False, "savepoint": False, "startNanos": 0,
        "durationNanos": 20 * MS, "readOnly": False, "rollbackOnly": False, "failureClass": None, "begun": True,
        "boundaryKnown": True, "ormSession": True, "thread": "t",
    }  # fmt: skip
    orm_clean: Row = {
        "source": "orm", "persistenceUnit": None, "statementsIncomplete": False, "statements": 1,
        "statementNanos": 5 * MS, "connectionAcquisitions": 1, "maxPoolAcquisitions": 1, "acquisitionNanos": None,
        "flushes": 0, "commitFlushes": 0, "flushNanos": 0, "partialFlushes": 0, "partialFlushNanos": 0,
        "unknownFlushes": 0, "unknownFlushNanos": 0, "dirtyEntities": 0, "entitiesInContext": 2,
        "entitiesLowerBound": True, "wrote": False, "flushTimeline": [],
    }  # fmt: skip
    select: Row = {
        "source": "sql", "sql": "select id from items where owner = ?", "callSite": "app.py:1", "dataSource": "db",
        "failed": False, "provenance": "EXECUTION", "durationNanos": 5 * MS, "completedNanos": 10 * MS, "thread": "t",
        "sqlEffect": "read",
    }  # fmt: skip
    run.request(f"GET {ITEMS}", tx, select, orm_clean)


def _called_out_in_a_transaction(run: Sampled, _: int) -> None:
    tx: Row = {
        "source": "transaction", "method": "app.py:1", "startNanos": 0, "durationNanos": 30 * MS, "begun": True,
        "boundaryKnown": True, "savepoint": False,
    }  # fmt: skip
    call = {"source": "rest-client", "method": "GET", "host": "stock", "path": "/items"}
    run.request(f"GET {ITEMS}", tx, {**call, "durationNanos": 25 * MS, "completedNanos": 27 * MS})


# one of ten sampled requests of a route, which together make the kind answer
REQUEST_OF: dict[str, Callable[[Sampled, int], object]] = {
    "route-time-breakdown": lambda run, n: run.request(f"GET {ITEMS}", spent("sql", n * 40, 28)),
    "route-latency-outliers": _slow_once,
    "exception-hotspots": lambda run, _: run.request(f"GET {ITEMS}", _raised()),
    "errors-behind-2xx": lambda run, _: run.request(f"GET {ITEMS}", _raised()),
    "repeated-selects": lambda run, _: run.request(f"GET {ITEMS}", *(_read(at) for at in range(0, 100, 10))),
    "connections-per-request": lambda run, _: run.request(f"GET {ITEMS}", connection(0, 20), connection(5, 5)),
    "pool-demand": lambda run, _: run.request(f"GET {ITEMS}", timeout()),
    "safe-method-dml": lambda run, _: run.request(f"GET {ITEMS}", _write(1)),
    "split-transaction-writes": lambda run, _: run.request(
        f"POST {ITEMS}", {**_write(1), "dataSource": "one"}, {**_write(3), "dataSource": "two"}
    ),
    "unbatched-write-loop": lambda run, _: run.request(f"POST {ITEMS}", *(_write(at) for at in range(12))),
    "orm-auto-flush": lambda run, _: run.request(f"POST {ITEMS}", _orm_work()),
    "large-persistence-context": lambda run, _: run.request(f"POST {ITEMS}", _orm_work()),
    "slow-flush": lambda run, _: run.request(f"POST {ITEMS}", _orm_work()),
    "connection-reacquisition": lambda run, _: run.request(f"POST {ITEMS}", _orm_work()),
    "readonly-candidate-transaction": _readonly_tx,
    "transaction-across-remote-call": _called_out_in_a_transaction,
    "large-result-set": lambda run, _: run.request(f"GET {ITEMS}", _read(1, 900)),
    "event-loop-blocking": lambda run, _: run.request(f"GET {ITEMS}", {**_read(1), "onEventLoop": True}),
    "gc-inflated-latency": _paused_by_a_collection,
    "ai-usage-by-route": lambda run, _: run.request(f"GET {ITEMS}", _model_call()),
    "framework-warnings-by-route": lambda run, _: run.request(f"GET {ITEMS}", _warned()),
    "work-after-response": _worked_after_its_response,
}
EVALUATED = [spec.kind for spec in KINDS if spec.evaluate is not None]
# the kinds that also read the failures of the requests that were left out: how many requests they compare with
ELIGIBLE = {
    "exception-hotspots": 100, "framework-warnings-by-route": 100, "errors-behind-2xx": None, "pool-demand": None,
    "work-after-response": 100,
}  # fmt: skip


def _kept_work() -> list[Row]:
    """What a request that was left out can have: its statements, connections and calls that failed or were slow."""
    slow = {"failedOrSlow": True, "onEventLoop": True}
    writes = [{**_write(at), **slow, "dataSource": name} for at in range(12) for name in ("one", "two")]
    reads = [{**_read(at, 900), **slow} for at in range(0, 100, 10)]
    held = [{**connection(at, 800), **slow, "statements": None} for at in (0, 5)]
    return [*writes, *reads, *held, {**_model_call(), "failed": True}]


def _answer(kind: str, unsampled: int) -> tuple[Row, list[Row]]:
    """The check and the rows of ``kind`` over ten sampled requests, each followed by its share of ``unsampled``: most
    are only counted, one in three was kept with the work of it that failed or was slow."""
    run = Sampled(QUIET)
    route = (
        "POST"
        if kind
        in {
            "split-transaction-writes",
            "unbatched-write-loop",
            "orm-auto-flush",
            "large-persistence-context",
            "slow-flush",
            "connection-reacquisition",
        }
        else "GET"
    )
    for n in range(10):
        REQUEST_OF[kind](run, n)
        for left_out in range(unsampled // 10):
            if left_out % 3:
                run.routine(f"{route} {ITEMS}", 1)
            else:
                run.left_out(f"{route} {ITEMS}", *_kept_work(), took_ms=900)
    report: Any = run.service().report()
    check = next(check for check in report["checks"] if check["kind"] == kind)
    return check, [row for row in report["observations"] if row["kind"] == kind]


def test_implemented_kinds_without_an_evaluator_are_explicitly_pinned() -> None:
    """Any kind that gains an evaluator automatically joins EVALUATED and must produce a non-empty control answer."""
    assert [spec.kind for spec in KINDS if spec.implemented and spec.evaluate is None] == ["lazy-sql-after-handler"]


@pytest.mark.parametrize("kind", EVALUATED)
def test_ten_sampled_requests_make_a_kind_answer(kind: str) -> None:
    """The control of the comparison below: every evaluated kind must produce a finding before comparing."""
    assert len(_answer(kind, 0)[1]) == 1


@pytest.mark.parametrize("kind", [kind for kind in EVALUATED if kind not in ELIGIBLE])
def test_ninety_requests_that_were_left_out_change_nothing_a_kind_says(kind: str) -> None:
    assert _answer(kind, 90) == _answer(kind, 0)


@pytest.mark.parametrize("kind", ELIGIBLE)
def test_ninety_requests_that_were_left_out_only_change_what_a_failure_is_compared_with(kind: str) -> None:
    (alone,), (mixed,) = _answer(kind, 0)[1], _answer(kind, 90)[1]
    same = ("id", "subject", "status", "affected", "exemplarRequestIds", "evidenceRows", "listed")
    assert {key: mixed[key] for key in same} == {key: alone[key] for key in same}
    assert mixed["eligible"] == ELIGIBLE[kind]
