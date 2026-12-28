"""Runtime Insights ``connections-per-request`` over the journal's ``http`` and ``connection`` sources.

BootUI ``ConnectionsPerRequest.java:24-41`` (evaluation) and ``:101-132`` (``maxHeldTogether``). The synthetic runs
write the connection event with the keys the P-connection producer writes (``sqla/connections._offer``); the
real-install test runs a FastAPI app on a pooled sqlite file engine, so the producer, the join and the pool size are the
production ones.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import InsightsService, PoolLookups
from sharpit.engine.masking import Exposure, Masker

KIND = "connections-per-request"
MS = 1_000_000
Row = dict[str, Any]
PoolSizes = Callable[[str], int | None]


def connection(data_source: str | None, checkout_ns: int, held_ns: int) -> Row:
    """``ObservationFixtures.connection``: a connection of ``data_source`` held ``held_ns`` from ``checkout_ns``."""
    return {
        "source": "connection", "epochMillis": 1, "durationNanos": held_ns, "traceId": None, "thread": "MainThread",
        "failedOrSlow": False, "dataSource": data_source, "waitNanos": 0, "statements": 1, "checkoutNanos": checkout_ns,
    }  # fmt: skip


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED, pool_sizes: PoolSizes | None = None) -> None:
        self.journal = RuntimeJournal(masker=Masker(exposure, True))
        self.requests = 0
        self.pool_sizes = pool_sizes

    def request(self, route: str, *children: Row, at_ms: int = 1) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        method, _, template = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, template, None, 0, 30_000_000)
        for child in children:
            self.journal.offer({**child, "requestId": request_id, "epochMillis": at_ms})
        self.journal.offer(http_event(info, [], at_ms * MS, 200, template))
        return request_id

    def service(self) -> InsightsService:
        return InsightsService(self.journal, pool_lookups=PoolLookups(self.pool_sizes))

    def check(self) -> Row:
        return next(c for c in self.service().report()["checks"] if c["kind"] == KIND)

    def rows(self) -> list[Row]:
        return [o for o in self.service().report()["observations"] if o["kind"] == KIND]


def by_route(run: Run) -> dict[str, Row]:
    return {str(r["subject"]): r for r in run.rows()}


def row_of(run: Run, route: str) -> Row:
    found = by_route(run)
    assert route in found, f"no finding for {route}: {sorted(found)}"
    return found[route]


def sizes(**by_name: int) -> PoolSizes:
    return by_name.get


# ported: RuntimeInsightsServiceTests.connectionsHeldTogetherAreFoundAndBackToBackConnectionsAreNot
def test_connections_held_together_are_found_and_back_to_back_connections_are_not() -> None:
    run = Run(pool_sizes=lambda name: 10 if name == "db" else None)
    # Nested: an inner connection checked out and released while the outer one is held.
    run.request("POST /api/orders", connection("db", 1_000, 50_000_000), connection("db", 10_000_000, 5_000_000))
    # Sequential: the second checked out exactly when the first was released.
    run.request("POST /api/payments", connection("db", 0, 10_000_000), connection("db", 10_000_000, 10_000_000))
    # Two data sources at once are two pools, each holding one.
    run.request("POST /api/report", connection("db", 0, 10_000_000), connection("audit", 1_000, 5_000_000))
    found = by_route(run)
    assert set(found) == {"POST /api/orders"}
    row = found["POST /api/orders"]
    assert row["sentence"] == "`POST /api/orders` held 2 connections of `db` at the same time in 1 of 1 request."
    check = str(row["whatToCheck"][1])  # type: ignore[index]
    assert "maximum of 10 connections" in check
    assert "If checkouts are nested" in check
    assert "concurrent" not in check
    assert "estimate" not in check
    unsized = Run()
    unsized.request("POST /api/orders", connection("db", 1_000, 50_000_000), connection("db", 10_000_000, 5_000_000))
    unsized_check = str(row_of(unsized, "POST /api/orders")["whatToCheck"][1])  # type: ignore[index]
    assert "Check the pool's maximum size" in unsized_check
    assert "floor(" not in unsized_check


# ported: RuntimeInsightsServiceTests.higherConnectionOverlapAndSmallPoolLimitsRemainFactsRatherThanExhaustionEstimates
def test_higher_connection_overlap_and_small_pool_limits_remain_facts_rather_than_exhaustion_estimates() -> None:
    def check_for(pool: int) -> Row:
        run = Run(pool_sizes=lambda name: pool)
        run.request(
            "POST /api/orders",
            connection("db", 0, 30 * MS),
            connection("db", 1_000, 20 * MS),
            connection("db", 2_000, 10 * MS),
        )
        return row_of(run, "POST /api/orders")

    sized = check_for(10)
    sized_check = str(sized["whatToCheck"][1])  # type: ignore[index]
    assert "maximum of 10 connections" in sized_check
    assert "concurrent requests" not in sized_check
    assert "held 3 connections" in str(sized["sentence"])

    small_check = str(check_for(1)["whatToCheck"][1])  # type: ignore[index]
    assert "maximum of 1 connection against" in small_check
    assert "concurrent request" not in small_check


# ported: RuntimeInsightsServiceTests.connectionOverlapDoesNotEstablishNestedHoldAndWait
@pytest.mark.parametrize(
    "provenance", ["parallel", "same-execution", "unknown-thread", "blank-thread", "reused-thread"]
)
def test_connection_overlap_does_not_establish_nested_hold_and_wait(provenance: str) -> None:
    thread = None if provenance == "unknown-thread" else ("" if provenance == "blank-thread" else "worker")
    first_execution = "task-first"
    second_execution = first_execution if provenance == "same-execution" else "task-second"
    run = Run(pool_sizes=lambda name: 10)
    run.journal.offer(
        {
            **connection("db", 1_000, 50_000_000),
            "requestId": "r1",
            "executionId": first_execution,
            "thread": thread,
            "epochMillis": 1,
        }
    )
    run.journal.offer(
        {
            **connection("db", 10_000_000, 5_000_000),
            "requestId": "r1",
            "executionId": second_execution,
            "thread": "other-worker" if provenance == "parallel" else thread,
            "epochMillis": 1,
        }
    )
    run.request("POST /api/overlap")

    overlap = row_of(run, "POST /api/overlap")
    sentence = str(overlap["sentence"])
    assert "held 2 connections" in sentence
    assert "in 1 of 1 request" in sentence
    assert overlap["eligible"] == 1
    assert overlap["affected"] == 1
    checks = [str(item) for item in overlap["whatToCheck"]]  # type: ignore[attr-defined]
    joined_checks = " ".join(checks)
    assert "10 concurrent" not in joined_checks
    assert "floor(" not in joined_checks
    assert "while waiting for another connection" not in joined_checks
    assert "hold-and-wait" not in joined_checks
    assert any("parallel" in item and "nested" in item for item in checks)
    assert "hold-and-wait" not in sentence
    assert "floor(" not in sentence
    limitations = [str(item) for item in overlap["limitations"]]  # type: ignore[attr-defined]
    assert limitations == [
        "Counts logical connections the application obtained, not physical connections. Overlap does not establish "
        "waiting or deadlock.",
        "Captured checkout thread names and execution ids do not establish serial ownership or nesting, so no "
        "hold-and-wait concurrency estimate is inferred.",
        "The current pool maximum may differ from when these connections were recorded.",
    ]
    assert not any("floor(" in item for item in limitations)
    assert not any(
        "hold-and-wait" in item and "no hold-and-wait concurrency estimate is inferred" not in item
        for item in limitations
    )


# BootUI fixture ObservationFixtures.connectionsPerRequest (positive): a REQUIRES_NEW connection inside the outer one
def test_connections_per_request_the_whole_finding_row() -> None:
    run = Run(pool_sizes=sizes(db=10))
    run.request(
        "POST /api/insights/orders/{id}/confirm", connection("db", 10 * MS, 5 * MS), connection("db", 1_000, 50 * MS)
    )
    row = row_of(run, "POST /api/insights/orders/{id}/confirm")
    assert row["eligible"] == 1
    assert row["affected"] == 1
    assert row["exemplarRequestIds"] == ["r1"]
    assert row["whatToCheck"] == [
        "Check whether these checkouts were nested, such as a second session opened inside a transaction, or parallel "
        "independent work (Transactions).",
        "Compare the pool's current maximum of 10 connections against the work that uses it. If checkouts are "
        "nested, could a request need another connection while holding one (Connection Pools)?",
    ]
    assert row["limitations"] == [
        "Counts logical connections the application obtained, not physical connections. Overlap does not establish "
        "waiting or deadlock.",
        "Captured checkout thread names and execution ids do not establish serial ownership or nesting, so no "
        "hold-and-wait concurrency estimate is inferred.",
        "The current pool maximum may differ from when these connections were recorded.",
    ]
    detail = run.service().insight(str(row["id"]))
    assert detail["columns"] == ["Request", "Connections held together"]
    assert [r["cells"] for r in detail["rows"]] == [["r1", "2"]]


def test_connections_per_request_without_a_pool_size_says_so() -> None:
    run = Run(pool_sizes=sizes(other=4))  # a name it does not know: no size
    run.request("GET /a", connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    row = row_of(run, "GET /a")
    assert row["limitations"] == [
        "Counts logical connections the application obtained, not physical connections. Overlap does not establish "
        "waiting or deadlock.",
        "Captured checkout thread names and execution ids do not establish serial ownership or nesting, so no "
        "hold-and-wait concurrency estimate is inferred.",
        "The pool's maximum size is unavailable.",
    ]


@pytest.mark.parametrize("pool", [0, -3])
def test_connections_per_request_a_non_positive_pool_size_is_unknown(pool: int) -> None:
    run = Run(pool_sizes=lambda name: pool)  # ``InsightsSnapshot.poolSize``: size <= 0 is empty
    run.request("GET /a", connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    row = row_of(run, "GET /a")
    assert "Check the pool's maximum size" in str(row["whatToCheck"][1])  # type: ignore[index]
    assert "floor(" not in str(row["whatToCheck"][1])  # type: ignore[index]
    assert "The pool's maximum size is unavailable." in row["limitations"]  # type: ignore[operator]


def test_connections_per_request_a_failing_pool_size_lookup_is_unknown() -> None:
    def boom(name: str) -> int | None:
        raise RuntimeError(name)

    run = Run(pool_sizes=boom)  # ``InsightsSnapshot.poolSize`` swallows a RuntimeException
    run.request("GET /a", connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    row = row_of(run, "GET /a")
    assert "Check the pool's maximum size" in str(row["whatToCheck"][1])  # type: ignore[index]
    assert "floor(" not in str(row["whatToCheck"][1])  # type: ignore[index]
    assert "The pool's maximum size is unavailable." in row["limitations"]  # type: ignore[operator]


def test_connections_per_request_rows_run_most_held_first_and_exemplars_are_the_top_three() -> None:
    run = Run(pool_sizes=sizes(db=10))
    two = (connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    three = (*two, connection("db", 2_000, 1 * MS))
    ids = [
        run.request("GET /a", *two),
        run.request("GET /a", *three),
        run.request("GET /a", *two),
        run.request("GET /a", *two),
    ]
    run.request("GET /a", connection("db", 0, 10 * MS))  # one connection: not a row
    row = row_of(run, "GET /a")
    assert row["sentence"] == "`GET /a` held 3 connections of `db` at the same time in 4 of 5 requests."
    assert row["exemplarRequestIds"] == [ids[1], ids[0], ids[2]]
    detail = run.service().insight(str(row["id"]))
    assert [r["cells"] for r in detail["rows"]] == [[ids[1], "3"], [ids[0], "2"], [ids[2], "2"], [ids[3], "2"]]
    assert "Compare the pool's current maximum of 10 connections" in str(row["whatToCheck"][1])  # type: ignore[index]
    assert "concurrent requests" not in str(row["whatToCheck"][1])  # type: ignore[index]


def test_connections_per_request_one_finding_per_route_and_data_source() -> None:
    run = Run(pool_sizes=sizes(db=10, audit=2))
    run.request(
        "GET /a", connection("db", 0, 9 * MS), connection("db", 1_000, 2 * MS), connection("audit", 0, 9 * MS),
        connection("audit", 1_000, 2 * MS),
    )  # fmt: skip
    run.request("GET /b", connection("db", 0, 9 * MS), connection("db", 1_000, 2 * MS))
    rows = run.rows()
    assert sorted((r["subject"], str(r["sentence"]).split(" of `")[1][:5]) for r in rows) == [
        ("GET /a", "audit"), ("GET /a", "db` a"), ("GET /b", "db` a"),
    ]  # fmt: skip
    assert len({r["id"] for r in rows}) == 3
    assert run.check()["eligibleRequests"] == 2
    assert run.check()["findings"] == 3


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ((0, 10), (10, 10)),  # back to back: a release comes before a checkout at the same instant
        ((0, 5), (6, 5)),  # a gap
    ],
)
def test_connections_per_request_sequential_connections_are_not_held_together(
    first: tuple[int, int], second: tuple[int, int]
) -> None:
    run = Run()
    run.request(
        "GET /a", connection("db", first[0] * MS, first[1] * MS), connection("db", second[0] * MS, second[1] * MS)
    )
    assert run.rows() == []
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert check["eligibleRequests"] == 1


def test_connections_per_request_a_connection_with_no_name_or_clock_is_counted_apart() -> None:
    run = Run()
    run.request("GET /a", connection(None, 0, 10 * MS), connection("db", 1_000, 2 * MS), connection("db", -1, 1 * MS))
    assert run.rows() == []  # one nameless, one without a checkout time: neither is told apart, neither counts
    reason = str(run.check()["reason"])
    assert "2 connections had no data source name or checkout time, so they are not counted as held together" in reason
    run = Run()
    run.request("GET /a", connection(None, 0, 10 * MS))
    assert "1 connection had no data source name or checkout time, so it is not counted" in str(run.check()["reason"])


def test_connections_per_request_all_counted_leaves_no_uncounted_note() -> None:
    run = Run()
    run.request("GET /a", connection("db", 0, 10 * MS))
    assert run.check()["reason"] is None


def test_connections_per_request_metadata_only_withholds_and_says_so() -> None:
    run = Run(Exposure.METADATA_ONLY)  # the journal nulls ``requestId`` at this exposure
    run.request("GET /a", connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == (
        "Request ids are withheld at METADATA_ONLY exposure, so connections cannot be placed in a request "
        "(SHARPIT_EXPOSE_VALUES)."
    )
    assert run.rows() == []


def test_connections_per_request_a_dropped_connection_event_makes_the_check_partial() -> None:
    run = Run()
    run.request("GET /a", connection("db", 0, 10 * MS), connection("db", 1_000, 2 * MS))
    run.journal.count_dropped("connection")
    assert run.check()["status"] == "PARTIAL"


def test_connections_per_request_a_connection_of_no_request_joins_nothing() -> None:
    run = Run()
    run.journal.offer({**connection("db", 0, 10 * MS), "requestId": "nobody"})
    run.journal.offer({**connection("db", 1_000, 2 * MS), "requestId": "nobody"})
    run.request("GET /a")
    assert run.rows() == []
    check = run.check()
    assert check["eligibleRequests"] == 0
    assert (
        "1 requests or executions had no observed logical connection; SQL execution capture alone does not "
        "establish connection absence."
    ) in str(check["reason"])


# ported: RuntimeInsightsCaptureCounterTests.connectionFindingDenominatorsBelongToTheirObservedDataSource
def test_connection_finding_denominators_belong_to_their_observed_data_source() -> None:
    run = Run()
    run.request("GET /pools", connection("db", 0, 30 * MS), connection("db", 1_000, 5 * MS))
    run.request("GET /pools", connection("audit", 1_000, 1_000))
    run.request("GET /pools")
    check = run.check()
    assert check["eligibleRequests"] == 2
    assert (
        "1 requests or executions had no observed logical connection; SQL execution capture alone does not "
        "establish connection absence."
    ) in str(check["reason"])
    rows = run.rows()
    assert len(rows) == 1
    assert rows[0]["eligible"] == 1
    assert rows[0]["affected"] == 1
    assert "in 1 of 1 request." in str(rows[0]["sentence"])


# ported: RuntimeInsightsService.visibleEntries (the left-out rule, #181), applied to this kind
def test_connections_per_request_a_request_that_lost_an_event_is_left_out() -> None:
    run = Run()
    run.journal.max_events = 4
    run.request("GET /a", connection("db", 10_000, 50_000), connection("db", 20_000, 50_000), at_ms=1_000)
    run.request("GET /b", connection("db", 10_000, 10_000), at_ms=2_000)  # evicts r1's first connection
    check = run.check()
    assert check["eligibleRequests"] == 1  # only r2 is judged
    assert "1 request or execution started before events the journal evicted or cleared" in str(check["reason"])
    assert not run.rows()  # r1's retained connection alone is not a pair, and its lost one is not guessed at


def test_a_failed_checkout_is_neither_held_nor_counted_as_unplaced():
    """It held no connection: it must not read as one without a checkout time (``ConnectionsPerRequest`` skips it)."""
    failure = {
        "source": "connection", "durationNanos": 0, "traceId": None, "thread": "MainThread", "failedOrSlow": True,
        "dataSource": "db", "waitNanos": None, "failed": True, "exceptionClass": "sqlalchemy.exc.OperationalError",
        "sqlState": None,
    }  # fmt: skip
    run = Run()
    run.request("GET /a", connection("db", 0, 5 * MS), failure)
    check = run.check()
    assert (check["eligibleRequests"], check["findings"]) == (1, 0)
    assert "no data source name or checkout time" not in (check["reason"] or "")
