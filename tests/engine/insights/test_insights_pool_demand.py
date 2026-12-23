"""``pool-demand`` over synthetic journals (BootUI ``PoolDemandTests``): what is proven, and what stays unknown.

The connection, failure and exception events carry the keys their producers write; the pools and open leases are given.
The production path is tests/fastapi/test_pool_demand_real_install.py.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.pool_demand import Measurement, measure
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqla import leases
from sharpit.engine.sqla.leases import Lease, OpenConnections, PoolFacts, Pools
from sharpit.engine.tools import COMMANDS

KIND = "pool-demand"
MS = 1_000_000
START = 1_000 * MS  # the first recorded checkout
Row = dict[str, Any]

SUBJECT = "Connection pools of this process"
CLEAN = (
    "For 1 data source, no checkout timeout was recorded, and no recorded checkout found every connection in use. "
    "A wait while connection attempts were failing is not seen."
)
UNKNOWN = "SQLAlchemy does not report how long a checkout waited."

QUIET = PoolFacts(data_source="db", maximum=2, timeout_ms=30_000, most=1)
FULL = replace(QUIET, most=2, doubts=(leases.FULL,))


def connection(at_ms: float, held_ms: float, *, statements: int = 1, name: str = "db", thread: str = "worker-1") -> Row:
    return {
        "source": "connection", "epochMillis": 1, "durationNanos": int(held_ms * MS), "traceId": None,
        "thread": thread, "failedOrSlow": False, "dataSource": name, "waitNanos": 0, "statements": statements,
        "checkoutNanos": START + int(at_ms * MS),
    }  # fmt: skip


def failure(name: str | None = "db") -> Row:
    return {
        "source": "connection", "epochMillis": 1, "durationNanos": 0, "traceId": None, "thread": "worker-1",
        "failedOrSlow": True, "dataSource": name, "waitNanos": None, "failed": True,
        "exceptionClass": "sqlalchemy.exc.OperationalError", "sqlState": "08001",
    }  # fmt: skip


def timeout(exception_class: str = "sqlalchemy.exc.TimeoutError", *causes: str) -> Row:
    return {
        "source": "exception", "epochMillis": 1, "traceId": None, "exceptionClass": exception_class,
        "types": [*causes, exception_class],
    }  # fmt: skip


def spent(source: str, at_ms: float, took_ms: float, **fields: object) -> Row:
    """An event of work that ran from ``at_ms`` for ``took_ms``."""
    done = START + int((at_ms + took_ms) * MS)
    return {
        "source": source, "epochMillis": 1, "traceId": None, "durationNanos": int(took_ms * MS),
        "completedNanos": done, "provenance": "EXECUTION", "sql": "select 1", "dataSource": None, **fields,
    }  # fmt: skip


class Run:
    def __init__(
        self,
        *pools: PoolFacts,
        opened: OpenConnections | None = None,
        gaps: tuple[str, ...] = (),
        left_out: bool = False,
    ) -> None:
        self.journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True))
        self.pools = Pools(pools or (QUIET,), left_out, gaps)
        self.opened = opened or OpenConnections()
        self.requests = 0

    def request(self, route: str, *children: Row) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        method, _, template = route.partition(" ")
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        info = RequestInfo(request_id, "ctx", method, template, None, 0, 30_000_000)
        self.journal.offer(http_event(info, [], MS, 200, template))
        return request_id

    def offer(self, *events: Row) -> None:
        for event in events:
            self.journal.offer({**event, "requestId": None})

    def service(self) -> InsightsService:
        return InsightsService(self.journal, open_connections=lambda: self.opened, pool_facts=lambda: self.pools)

    def check(self) -> Row:
        return next(c for c in self.service().report()["checks"] if c["kind"] == KIND)

    def rows(self) -> list[Row]:
        return [o for o in self.service().report()["observations"] if o["kind"] == KIND]

    def only(self) -> Row:
        rows = self.rows()
        assert len(rows) == 1
        return rows[0]

    def measured(self, name: str = "db") -> Measurement:
        found = measure(replace(project(self.journal), pools=self.pools, open_connections=self.opened))
        assert name in found
        return found[name]


def test_a_pool_not_seen_full_is_reported_with_what_was_recorded_and_nothing_more():
    run = Run()
    run.request("GET /a", connection(0, 5))
    check = run.check()
    assert (check["status"], check["eligibleRequests"], check["findings"]) == ("EVALUATED", 1, 0)
    assert check["reason"] == CLEAN


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (Run(FULL), "a pool was full at least once"),
        (Run(replace(QUIET, doubts=(leases.CONNECT_FAILED,))), "a connect failed"),
        (Run(replace(FULL, doubts=(*FULL.doubts, leases.DETACHED))),
         "a pool was full at least once; a connection was detached from its pool"),
        (Run(replace(QUIET, data_source="another")), "its pool is not known"),
        (Run(QUIET, replace(FULL, current=False)), "a pool was full at least once"),
        (Run(QUIET, gaps=(leases.RECORD_LOST,)), "the record of a pool that no longer exists was given up"),
    ],
    ids=["was-full", "connect-failed", "both", "not-known", "replaced-pool-was-full", "gap"],
)  # fmt: skip
def test_an_undecided_data_source_is_eligible_work_and_states_its_reason(run: Run, reason: str):
    """BootUI's evaluator fed with SQLAlchemy's zero waits would call each of these pools healthy."""
    run.request("GET /a", *(connection(n, 5) for n in range(30)))
    check = run.check()
    assert (check["status"], check["eligibleRequests"], check["findings"]) == ("EVALUATED", 1, 0)
    assert check["reason"] == f"1 data source is undecided: {reason}. {UNKNOWN}"


def test_the_reasons_of_several_undecided_data_sources_are_counted():
    run = Run(FULL, replace(QUIET, data_source="b", doubts=(*FULL.doubts, leases.CONNECT_FAILED)))
    run.request("GET /a", connection(0, 5), connection(0, 5, name="b"))
    assert run.check()["reason"] == (
        f"2 data sources are undecided: a pool was full at least once (2 of 2); a connect failed (1 of 2). {UNKNOWN}"
    )


def test_a_failed_connect_alone_is_eligible_work():
    """BootUI's ``collectEvents`` counts a failed attempt as work of its data source and of its request."""
    run = Run(replace(QUIET, doubts=(leases.CONNECT_FAILED,)))
    run.request("GET /a", failure())
    check = run.check()
    assert (check["status"], check["eligibleRequests"]) == ("EVALUATED", 1)


def test_an_undecided_data_source_used_outside_any_request_is_eligible_work():
    run = Run(FULL)
    run.offer(connection(0, 5))
    check = run.check()
    assert (check["status"], check["eligibleRequests"]) == ("EVALUATED", 0)
    assert check["reason"] == f"1 data source is undecided: a pool was full at least once. {UNKNOWN}"


def test_a_cleared_recording_is_the_reason_of_an_undecided_data_source():
    run = Run()
    run.request("GET /a", connection(0, 5))
    run.journal.discard()
    run.request("GET /a", connection(0, 5))
    assert f"1 data source is undecided: the recording was cleared. {UNKNOWN}" in run.check()["reason"]


def test_a_dropped_event_is_the_reason_of_an_undecided_data_source():
    run = Run()
    run.request("GET /a", connection(0, 5))
    run.journal.count_dropped("exception")
    assert "1 data source is undecided: an event was dropped." in run.check()["reason"]


def test_without_the_exception_source_a_data_source_is_undecided():
    """A timeout would leave no trace."""
    run = Run()
    run.journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True), sources=("http", "connection"))
    run.request("GET /a", connection(0, 5))
    assert "1 data source is undecided: exceptions are not available." in run.check()["reason"]


def test_a_suspended_request_capture_is_the_reason_of_an_undecided_data_source():
    run = Run()
    run.request("GET /a", connection(0, 5))
    run.journal.mark_http_suspended()
    assert "1 data source is undecided: the capture was suspended." in run.check()["reason"]


def test_an_agent_reads_what_was_recorded_and_not_that_the_check_is_complete():
    run = Run()
    run.request("GET /a", connection(0, 5))
    listed = agent_list(run.service().report(), None, None, Steps(COMMANDS))
    assert KIND not in listed["evaluatedChecks"]
    assert f"{KIND}: EVALUATED, partly: {CLEAN}" in listed["checksNotRun"]


def test_a_pool_that_cannot_be_judged_is_never_a_complete_check_for_an_agent():
    run = Run(QUIET, replace(FULL, data_source="reports"))
    run.request("GET /a", connection(0, 5), connection(0, 5, name="reports"))
    listed = agent_list(run.service().report(), None, None, Steps(COMMANDS))
    assert KIND not in listed["evaluatedChecks"]


def test_a_pool_without_a_queue_is_not_undecided():
    run = Run(replace(QUIET, maximum=None, timeout_ms=None, most=0))
    run.request("GET /a", connection(0, 5))
    assert run.check()["reason"] == CLEAN


# ported: PoolDemandTests.deduplicatesOpenAndCompletedLeasesWithholdsOverlappingSqlAndDoesNotForceGrowthWhenP99MeetsTarget  # noqa: E501
def test_a_recorded_pool_timeout_is_reported_as_a_minimum_with_the_facts_of_the_one_pool():
    run = Run(FULL)
    slow = run.request("GET /slow", connection(0, 40), connection(50, 60))
    starved = run.request("GET /starved", timeout())
    row = run.only()
    assert row["subject"] == SUBJECT
    assert row["sentence"] == (
        "At least 1 checkout timed out: 1 on `GET /starved`. SQLAlchemy does not report which pool a timeout came "
        "from. The one pool observed in this process: `db` (limited to 2 connections, pool timeout 30000 ms, at least "
        "2 seen checked out at once). Median hold by data source name: `db` 40 ms."
    )
    assert (row["status"], row["eligible"], row["affected"]) == ("OBSERVED", 2, 1)
    assert row["exemplarRequestIds"] == [starved, slow]


def test_the_timeouts_of_a_process_with_two_pools_are_one_finding_that_lists_both():
    run = Run(replace(QUIET, data_source="a"), FULL)
    run.request("GET /a", connection(0, 5), connection(6, 5, name="a"))
    starved = run.request("GET /b", timeout())
    run.offer(timeout())
    row = run.only()
    assert (row["subject"], row["eligible"], row["affected"]) == (SUBJECT, 2, 1)
    assert row["sentence"] == (
        "At least 2 checkouts timed out: 1 on `GET /b`, 1 unattributed. SQLAlchemy does not report which pool a "
        "timeout came from. 2 pools observed in this process: `a` (limited to 2 connections, pool timeout 30000 ms, "
        "at least 1 seen checked out at once); `db` (limited to 2 connections, pool timeout 30000 ms, at least 2 seen "
        "checked out at once). Median hold by data source name: `a` 5.0 ms, `db` 5.0 ms."
    )
    assert row["exemplarRequestIds"][0] == starved


def test_every_data_source_is_undecided_beside_a_timeout():
    run = Run(QUIET, replace(QUIET, data_source="other"))
    run.request("GET /a", connection(0, 5), connection(6, 5, name="other"), timeout())
    check = run.check()
    assert check["reason"] == (
        "2 data sources are undecided: a checkout timed out, and SQLAlchemy does not report at which pool (2 of 2). "
        f"{UNKNOWN}"
    )
    assert check["eligibleRequests"] == 1


@pytest.mark.parametrize(
    ("facts", "text"),
    [
        (replace(QUIET, timeout_ms=None), "`db` (limited to 2 connections, no pool timeout, at least 1 seen checked"),
        (replace(QUIET, maximum=None, timeout_ms=None), "`db` (no pool limit)"),
        (replace(QUIET, maximum=None, timeout_ms=None, doubts=(leases.CLASS_UNKNOWN,)), "`db` (limit not known)"),
        (replace(QUIET, current=False), "`db`, a pool since replaced or discarded (limited to 2 connections"),
        (replace(QUIET, data_source=None, current=False), "a pool of an engine that is not registered (limited to"),
    ],
    ids=["no-timeout", "no-limit", "unknown-class", "replaced", "unregistered"],
)
def test_a_listed_pool_states_only_what_is_known_of_it(facts: PoolFacts, text: str):
    run = Run(facts)
    run.request("GET /a", timeout())
    assert text in run.only()["sentence"]


def test_a_cut_list_is_ordered_by_name_and_counts_the_pools_it_leaves_out():
    quiet = [replace(QUIET, data_source=f"a{n:02}") for n in range(12)]
    run = Run(*quiet, replace(FULL, data_source="z"))
    run.request("GET /a", timeout())
    sentence = run.only()["sentence"]
    assert "13 pools observed in this process: `a00` (" in sentence
    assert "`a09` (" in sentence
    assert "`a10`" not in sentence
    assert "Left out of this list: 3 more pools, 1 of them seen at the limit." in sentence


def test_the_number_seen_checked_out_is_stated_as_a_lower_bound():
    run = Run()
    run.request("GET /a", timeout())
    limitations = " ".join(run.only()["limitations"])
    assert "sharpit saw, a lower bound: connections that were still being opened" in limitations
    assert "use before the capture began" in limitations
    assert "over the life of a pool" not in limitations


def test_a_finding_says_that_a_wait_while_connects_fail_is_not_seen():
    run = Run()
    run.request("GET /a", timeout())
    assert "A wait while connection attempts were failing is not seen." in run.only()["limitations"]


def test_pools_without_a_record_are_said_to_be_left_out():
    run = Run(QUIET, replace(QUIET, current=False), left_out=True)
    run.request("GET /a", timeout())
    sentence = run.only()["sentence"]
    assert "`db`, a pool since replaced or discarded (" in sentence
    assert "Some other pools that no longer exist are not in this list." in sentence


def test_nothing_is_said_of_left_out_pools_when_none_was():
    run = Run(QUIET, replace(QUIET, current=False))
    run.request("GET /a", timeout())
    assert "not in this list" not in run.only()["sentence"]


def test_a_timeout_without_a_known_pool_is_reported():
    run = Run()
    run.pools = Pools()
    run.request("GET /a", timeout())
    assert "The pools of this process are not known." in run.only()["sentence"]


def test_the_sentence_names_three_routes_and_counts_the_timeouts_on_the_others():
    run = Run(FULL)
    for route, times in (("a", 1), ("b", 1), ("c", 1), ("d", 3), ("e", 2)):
        run.request(f"GET /{route}", *[timeout()] * times)
    assert (
        "At least 8 checkouts timed out: 3 on `GET /d`, 2 on `GET /e`, 1 on `GET /a`, 2 on other routes."
        in (run.only()["sentence"])
    )


def test_the_evidence_rows_count_checkouts_and_timeouts_apart():
    run = Run(FULL, opened=OpenConnections((Lease("db", 1, START + 900 * MS, "r1"),), START + 950 * MS))
    run.request("GET /a", connection(0, 4), connection(10, 6), connection(20, 8))
    run.request("GET /z", timeout(), connection(30, 2))
    run.offer(timeout(), timeout())
    detail = run.service().insight(run.only()["id"])
    assert detail["columns"] == ["Route or source", "Checkouts", "Timeouts", "Median hold (ms)"]
    assert [row["cells"] for row in detail["rows"]] == [
        ["Unattributed / background", "0", "2", "—"],
        ["GET /z", "1", "1", "2.0"],
        ["GET /a", "4", "0", "6.0"],
    ]


@pytest.mark.parametrize(
    ("events", "timeouts"),
    [
        ((timeout("shop.Unavailable", "sqlalchemy.exc.TimeoutError"),), 1),
        ((timeout(), timeout("shop.Unavailable", "sqlalchemy.exc.TimeoutError")), 1),
        ((timeout("a.First", "sqlalchemy.exc.TimeoutError"), timeout("b.Second", "sqlalchemy.exc.TimeoutError")), 1),
        ((timeout(), timeout()), 2),
    ],
    ids=["wrapped", "logged-then-wrapped", "wrapped-twice", "two-timeouts"],
)
def test_a_timeout_the_application_wrapped_is_counted_once(events: tuple[Row, ...], timeouts: int):
    """The count is a minimum, so a wrapper in a request that already has its timeout adds none."""
    run = Run(FULL)
    run.request("GET /a", connection(0, 5), *events)
    assert run.only()["sentence"].startswith(f"At least {timeouts} checkout")


def test_another_exception_is_not_a_pool_timeout():
    run = Run(FULL)
    run.request("GET /a", connection(0, 5), timeout("builtins.TimeoutError"), timeout("asyncio.TimeoutError"))
    assert run.rows() == []


def test_a_failed_connect_is_excluded_from_the_timeouts():
    run = Run(FULL)
    run.request("GET /a", connection(0, 5), failure(), timeout())
    measured, row = run.measured(), run.only()
    assert (measured.connect_errors, measured.completed) == (1, 1)
    assert "Excluded 1 failed connect from the timeouts." in row["limitations"]


def test_events_that_name_no_data_source_are_counted_as_left_out():
    run = Run()
    run.request("GET /a", connection(0, 5), failure(None))
    assert "1 connection event had no data source name or checkout time" in run.check()["reason"]


# ported: PoolDemandTests.deduplicatesOpenAndCompletedLeasesWithholdsOverlappingSqlAndDoesNotForceGrowthWhenP99MeetsTarget  # noqa: E501
def test_a_lease_read_open_and_recorded_as_released_is_counted_once():
    opened = (Lease("db", 1, START, None), Lease("db", 1, START + 2 * MS, None))
    run = Run(opened=OpenConnections(opened, START + 10 * MS))
    run.request("GET /a", connection(0, 5))
    measured = run.measured()
    assert (measured.completed, measured.in_flight) == (1, 1)


# ported: PoolDemandTests.countsSimultaneousBurstFullPoolWaitersAndAttributesTopNonSqlHoldRoute
def test_the_hold_time_outside_sql_names_its_leading_route():
    run = Run(FULL)
    run.request("GET /orders/quote", connection(0, 100), spent("sql", 10, 10), spent("ai", 15, 45), timeout())
    run.request("GET /fast", connection(200, 10), spent("sql", 200, 10))
    hold = run.measured().hold
    assert (hold.total_ns, hold.sql_ns, hold.non_sql_ns) == (110 * MS, 20 * MS, 90 * MS)
    assert hold.outbound_ns == 45 * MS
    assert run.only()["whatToCheck"][2] == (
        "Connections of `db` spent 82% of their SQL-qualified hold time outside SQL execution (led by "
        "`GET /orders/quote`; including outbound remote/AI calls; check the Transactions panel to shorten lease time "
        "before growing the pool)."
    )
    assert any("Outbound HTTP calls are not recorded" in text for text in run.only()["limitations"])
    assert any("does not explain a timeout" in text for text in run.only()["limitations"])


WORKER = "AnyIO worker thread"  # the thread of a route declared with def; an async route runs on the event loop's


def _nested(*threads: str) -> str:
    """The advice on a request that held two connections at once, one request for each thread."""
    run = Run(FULL)
    for thread in threads:
        run.request("GET /a", connection(0, 100, thread=thread), connection(10, 20, thread=thread), timeout())
    return next(check for check in run.only()["whatToCheck"] if "held 2 connections of `db`" in check)


def test_a_sync_route_that_held_two_connections_gets_a_pool_size_from_the_worker_limit():
    advice = _nested(WORKER)
    assert "`pool >= workers * (1) + 1`, where workers is AnyIO's worker thread limit, 40 by default" in advice


@pytest.mark.parametrize("threads", [("MainThread",), (WORKER, "MainThread")])
def test_an_async_route_that_held_two_connections_gets_no_pool_size(threads: tuple[str, ...]):
    assert "pool >=" not in _nested(*threads)


def test_an_async_route_that_held_two_connections_is_told_that_its_tasks_have_no_known_limit():
    assert "the number of asyncio tasks that can do so at once is not known" in _nested("MainThread")


def test_an_async_route_that_held_one_connection_leaves_the_pool_size_of_the_sync_route():
    run = Run(FULL)
    run.request("GET /a", connection(0, 100, thread=WORKER), connection(10, 20, thread=WORKER), timeout())
    run.request("GET /b", connection(0, 100, thread="MainThread"))
    assert any("pool >= workers * (1) + 1" in check for check in run.only()["whatToCheck"])


def test_a_connection_still_open_on_an_unknown_thread_gets_no_pool_size():
    opened = OpenConnections((Lease("db", 1, START + 5 * MS, "r1"),), START + 950 * MS)
    run = Run(FULL, opened=opened)
    run.request("GET /a", connection(0, 100, thread=WORKER), timeout())
    assert not any("pool >=" in check for check in run.only()["whatToCheck"])


@pytest.mark.parametrize("statements", [1, -1], ids=["counted", "unknown"])
def test_a_hold_whose_statements_were_not_timed_is_left_out_of_the_hold_time(statements: int):
    run = Run()
    run.request("GET /a", connection(0, 100, statements=statements))
    run.request("GET /idle", connection(200, 10, statements=0), spent("sql", 500, 1))
    assert run.measured().hold.total_ns == 10 * MS


# ported: PoolDemandTests.deduplicatesOpenAndCompletedLeasesWithholdsOverlappingSqlAndDoesNotForceGrowthWhenP99MeetsTarget  # noqa: E501
def test_a_request_that_held_two_connections_is_left_out_of_the_hold_time():
    run = Run(FULL)
    run.request("GET /a", connection(0, 100), connection(10, 20), spent("sql", 12, 5), timeout())
    measured = run.measured()
    assert measured.most_per_request == 2
    assert measured.hold.total_ns == 0
    assert any("held 2 connections of `db` simultaneously" in check for check in run.only()["whatToCheck"])


@pytest.mark.parametrize(
    ("statements", "sql", "held_ms", "sql_ms"),
    [
        (1, (spent("sql", 0, 2), spent("sql", 4, 400)), 406, 2),
        (0, (spent("sql", 4, 400),), 406, 0),
        (2, (spent("sql", 0, 2), spent("sql", 4, 200), spent("sql", 205, 199)), 0, 0),
        (-1, (spent("sql", 0, 2), spent("sql", 4, 400)), 0, 0),
    ],
    ids=["all-its-own-placed", "ran-none", "one-could-be-either", "count-unknown"],
)
def test_sql_run_while_another_data_source_was_held_is_not_taken_for_this_ones(
    statements: int, sql: tuple[Row, ...], held_ms: int, sql_ms: int
):
    """A SQL event names no data source: it is this hold's only when the lease's own count leaves no other choice."""
    run = Run(FULL, replace(QUIET, data_source="reports"))
    own, other = connection(0, 406, statements=statements), connection(3, 402, name="reports")
    run.request("GET /a", own, other, *sql)
    hold = run.measured().hold
    assert (hold.total_ns, hold.sql_ns) == (held_ms * MS, sql_ms * MS)


def test_leaks_and_an_incomplete_lease_list_are_named_as_limits():
    run = Run(FULL, opened=OpenConnections((), START, overflowed=True, leaked={"db": 2}))
    run.request("GET /a", connection(0, 5), timeout())
    limitations = run.only()["limitations"]
    assert "2 borrowed connections were garbage-collected without close()." in limitations
    assert any("4,096-lease cap" in text for text in limitations)
    assert run.measured().leaked == 2


def test_nothing_recorded_is_no_eligible_work():
    run = Run()
    run.request("GET /a")
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["reason"].startswith("No eligible work was recorded for this check.")


def crowded() -> Run:
    """A journal of 100 events after 1,000 connections, a tenth of them held for 2 s, each before 19 statements, and
    one timeout: it keeps nine long holds, the last four connections with their statements, and the timeout."""
    run = Run(FULL)
    run.journal = RuntimeJournal(max_events=100, masker=Masker(Exposure.MASKED, True))
    for n in range(1_000):
        held = 2_000 if n % 10 == 0 else 5
        run.offer(
            {**connection(n * 10, held), "failedOrSlow": held > 5}, *(spent("sql", n * 10, 0.1) for _ in range(19))
        )
    run.offer({**timeout(), "failedOrSlow": True})
    return run


def test_connections_kept_only_for_their_long_hold_do_not_move_the_median_hold():
    assert crowded().only()["sentence"].endswith("Median hold by data source name: `db` 5.0 ms.")


def test_connections_kept_only_for_their_long_hold_are_not_counted_among_the_checkouts():
    run = crowded()
    detail = run.service().insight(run.only()["id"])
    assert [row["cells"] for row in detail["rows"]] == [["Unattributed / background", "4", "1", "5.0"]]


# no BootUI test; covers PoolDemand.java:641-648
def test_the_limitations_say_that_timeouts_are_kept_longer_than_routine_checkouts():
    limitations = crowded().only()["limitations"]
    assert (
        "The runtime journal evicted 19901 events and dropped 0 at admission; reserved timeout events survive longer "
        "than routine checkouts."
    ) in limitations
    assert (
        "Left out of the checkouts and the median holds: 9 connections that the journal kept only because they were "
        "held long."
    ) in limitations


def test_the_sentence_says_how_many_timeouts_come_from_the_reserve():
    run = Run()
    run.journal = RuntimeJournal(max_events=100, masker=Masker(Exposure.MASKED, True))
    run.offer({**timeout(), "failedOrSlow": True}, {**timeout(), "failedOrSlow": True})
    run.offer(*({**timeout("builtins.ValueError"), "failedOrSlow": False} for _ in range(200)))
    run.offer({**timeout(), "failedOrSlow": True})
    assert run.only()["sentence"].startswith(
        "At least 3 checkouts timed out (2 of them kept by the journal only because they failed): "
    )
