"""The pool sizing report over synthetic journals (BootUI ``PoolSizingRecommendationServiceTests``).

SQLAlchemy reports no wait and names no pool for a timeout, so the report says so where BootUI has a number.
The production path is tests/fastapi/test_pool_sizing_real_install.py.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from tests.engine.insights.test_insights_pool_demand import (
    FULL,
    MS,
    QUIET,
    START,
    Row,
    Run,
    connection,
    crowded,
    failure,
    spent,
    timeout,
)

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import DISABLED, InsightsService
from sharpit.engine.collectors.insights.sqlcapture import PANEL_OFF, SqlCapture
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqla import leases
from sharpit.engine.sqla.leases import Leak, Lease, OpenConnections, PoolFacts, Pools

INSUFFICIENT, NO_RESIZE, SHORTEN = "INSUFFICIENT_EVIDENCE", "NO_RESIZE_NEEDED", "SHORTEN_HOLD_TIME_FIRST"
NOT_NAMED = "SQLAlchemy does not report at which pool"


class Sizing(Run):
    names: tuple[str, ...] | None = None

    def service(self, **options: Any) -> InsightsService:
        names = self.names or tuple(f.data_source for f in self.pools.known if f.current and f.data_source)
        chosen: dict[str, Any] = {
            "open_connections": lambda: self.opened,
            "pool_facts": lambda: self.pools,
            "pool_names": lambda: list(dict.fromkeys(names)),
            **options,
        }
        return InsightsService(self.journal, **chosen)

    def sized(self, **options: Any) -> dict[str, Row]:
        return {pool["poolName"]: pool for pool in self.service(**options).pool_sizing()["pools"]}

    def pool(self, name: str = "db", **options: Any) -> Row:
        return self.sized(**options)[name]

    def use(self, times: int, name: str = "db", route: str = "GET /items") -> None:
        for n in range(times):
            self.request(route, connection(n * 10, 2, name=name))


def remote_hold(run: Sizing, times: int = 2, name: str = "db") -> None:
    """Connections held for 100 ms, of which 5 ms in SQL and 85 ms in an outbound call."""
    for n in range(times):
        at = 500 + n * 200
        run.request("POST /checkout", connection(at, 100, name=name), spent("sql", at + 1, 5), spent("ai", at + 10, 85))


# --- the decision, in its order ---


# ported: PoolSizingRecommendationServiceTests.distinguishesHealthyNoChangeInsufficientSampleDisabledSqlTraceAndShortenHoldTimeFirst  # noqa: E501
def test_a_healthy_pool_needs_no_resize_under_observed_traffic():
    run = Sizing(replace(QUIET, maximum=20))
    run.use(25)
    pool = run.pool()
    assert pool["status"] == NO_RESIZE
    assert pool["headline"] == "Current maximum: 20 · No resize needed under observed traffic."
    assert pool["candidateMaximumPoolSize"] is None
    assert "does not prove the pool is sized for production" in pool["explanation"]


def test_a_timeout_that_the_journal_no_longer_holds_is_not_denied():
    """The timeout is evicted before the checkouts, so the report speaks of the retained events only."""
    run = Sizing(replace(QUIET, maximum=20))
    run.journal = RuntimeJournal(max_events=60, masker=Masker(Exposure.MASKED, True))
    run.request("GET /a", timeout())
    run.use(100)
    pool = run.pool()
    assert pool["status"] == NO_RESIZE
    assert "no checkout timeout was retained" in pool["explanation"]


# ported: PoolSizingRecommendationServiceTests.distinguishesHealthyNoChangeInsufficientSampleDisabledSqlTraceAndShortenHoldTimeFirst  # noqa: E501
@pytest.mark.parametrize(("checkouts", "status"), [(5, INSUFFICIENT), (19, INSUFFICIENT), (20, NO_RESIZE)])
def test_twenty_checkouts_are_the_least_that_supports_a_conclusion(checkouts: int, status: str):
    run = Sizing()
    run.use(checkouts)
    pool = run.pool()
    assert pool["status"] == status
    assert (f"({checkouts} of 20 checkouts)" in pool["headline"]) is (status == INSUFFICIENT)


# ported: PoolSizingRecommendationServiceTests.distinguishesHealthyNoChangeInsufficientSampleDisabledSqlTraceAndShortenHoldTimeFirst  # noqa: E501
def test_a_pool_without_a_checkout_is_not_judged():
    run = Sizing(QUIET, replace(QUIET, data_source="idle"))
    run.use(25)
    pool = run.pool("idle")
    assert pool["status"] == INSUFFICIENT
    assert pool["headline"].endswith("(no checkouts recorded).")
    assert pool["observed"]["completedCheckouts"] == 0


# ported: PoolSizingRecommendationServiceTests.distinguishesHealthyNoChangeInsufficientSampleDisabledSqlTraceAndShortenHoldTimeFirst  # noqa: E501
def test_a_timeout_of_the_only_pool_with_holds_outside_sql_says_to_shorten_them():
    run = Sizing(FULL)
    remote_hold(run)
    run.request("POST /checkout", timeout())
    pool = run.pool()
    assert pool["status"] == SHORTEN
    assert "`pool-demand`, `transaction-across-remote-call` and `connections-per-request`" in pool["validationSteps"][0]
    assert pool["candidateMaximumPoolSize"] is None
    assert pool["configuration"]["snippet"] is None
    assert pool["observed"]["nonSqlHoldPercent"] == 95
    assert "(led by `POST /checkout`)" in pool["explanation"]
    assert "At least 1 checkout timed out" in pool["explanation"]


# ported: PoolSizingRecommendationServiceTests.distinguishesHealthyNoChangeInsufficientSampleDisabledSqlTraceAndShortenHoldTimeFirst  # noqa: E501
def test_with_sql_trace_off_no_pool_is_judged_and_no_count_is_shown():
    run = Sizing(QUIET, replace(QUIET, data_source="b"))
    run.use(25)
    pools = run.sized(
        sql_capture=lambda: SqlCapture.not_recorded(PANEL_OFF), panel_enabled=lambda panel: panel != "sql-trace"
    )
    assert [pool["status"] for pool in pools.values()] == [INSUFFICIENT] * 2
    assert [pool["observed"]["captureActive"] for pool in pools.values()] == [False] * 2
    assert [pool["observed"]["completedCheckouts"] for pool in pools.values()] == [None] * 2
    assert pools["db"]["explanation"] == PANEL_OFF


def test_a_hidden_connection_source_is_the_reason_that_no_pool_is_judged():
    run = Sizing()
    run.use(25)
    pool = run.pool(panel_enabled=lambda panel: panel != "sql-trace")
    assert pool["observed"]["captureActive"] is False
    assert "The sql-trace panel, whose evidence this reads, is disabled." in pool["explanation"]


def test_a_full_pool_whose_holds_are_outside_sql_is_not_told_to_shorten_them_without_a_timeout():
    run = Sizing(FULL)
    remote_hold(run, times=25)
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert "a pool was full at least once" in pool["explanation"]


def test_a_pool_of_one_connection_is_not_told_to_shorten_its_holds_because_of_a_timeout():
    run = Sizing(replace(FULL, maximum=1, most=1))
    remote_hold(run, times=25)
    run.request("GET /a", timeout())
    assert run.pool()["status"] == INSUFFICIENT


def test_a_timeout_of_a_pool_whose_holds_are_in_sql_leaves_it_undecided():
    run = Sizing(FULL)
    for n in range(25):
        run.request("GET /report", connection(n * 200, 100), spent("sql", n * 200 + 1, 95))
    run.request("GET /report", timeout())
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert NOT_NAMED in pool["explanation"]


@pytest.mark.parametrize(
    "others",
    [
        {"known": (FULL, replace(QUIET, data_source="b"))},
        {"known": (FULL, replace(QUIET, data_source=None, current=False))},
        {"known": (FULL, replace(QUIET, current=False))},
        {"known": (FULL,), "left_out": True},
    ],
    ids=["second", "unregistered", "replaced", "left-out"],
)
def test_a_timeout_beside_several_pools_leaves_each_undecided_and_is_shown(others: Row):
    run = Sizing()
    run.pools = Pools(gaps=(), **others)
    remote_hold(run, times=25)
    run.use(25, "b")
    run.request("GET /a", timeout(), timeout())
    for pool in run.sized().values():
        assert pool["status"] == INSUFFICIENT
        assert NOT_NAMED in pool["explanation"]
        assert any("At least 2 checkouts of this process timed out" in text for text in pool["limitations"])


@pytest.mark.parametrize("gap", ["cleared", "dropped", "suspended", "unobserved"])
def test_hold_times_of_a_window_with_gaps_do_not_say_to_shorten_them(gap: str):
    """A lost SQL event makes the time outside SQL look longer."""
    run = Sizing(FULL)
    if gap == "cleared":
        run.request("GET /a", connection(0, 1))
        run.journal.discard()
    remote_hold(run)
    run.request("GET /a", timeout())
    if gap == "dropped":
        run.journal.count_dropped("sql")
    if gap == "suspended":
        run.pools = replace(run.pools, gaps=(leases.SUSPENDED,))
    if gap == "unobserved":
        run.pools = replace(run.pools, known=(replace(FULL, doubts=(leases.FULL, leases.UNSEEN)),))
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert pool["observed"]["staleOrIncomplete"] is True


@pytest.mark.parametrize(("unseen", "stale"), [("db", True), ("orders", False)])
def test_only_the_pools_of_a_data_source_make_its_report_incomplete(unseen: str, stale: bool):
    """Events of an earlier pool that went unobserved belong to the data source too."""
    run = Sizing(replace(QUIET, number=2), replace(QUIET, data_source="orders", number=3))
    earlier = replace(QUIET, data_source=unseen, current=False, number=1, doubts=(leases.UNSEEN,))
    run.pools = replace(run.pools, known=(*run.pools.known, earlier))
    assert run.pool()["observed"]["staleOrIncomplete"] is stale


@pytest.mark.parametrize(
    ("facts", "status"),
    [
        (replace(QUIET, maximum=None), "Current maximum: none · Insufficient evidence."),
        (replace(QUIET, maximum=None, doubts=(leases.CLASS_UNKNOWN,)),
         "Current maximum: unknown · Insufficient evidence."),
    ],
    ids=["no-limit", "class-unknown"],
)  # fmt: skip
def test_a_pool_without_a_known_maximum_is_not_judged(facts: PoolFacts, status: str):
    run = Sizing(facts)
    run.use(25)
    pool = run.pool()
    assert (pool["status"], pool["headline"]) == (INSUFFICIENT, status)
    assert pool["currentMaximumPoolSize"] is None
    assert pool["observed"]["peakActiveConnections"] is None


def test_pools_that_cannot_be_read_are_listed_with_an_unknown_limit():
    run = Sizing()
    run.use(25)
    run.names, run.pools = ("db",), Pools()
    pool = run.pool()
    assert pool["headline"] == "Current maximum: unknown · Insufficient evidence."
    assert "could not be read" in pool["explanation"]


# ported: PoolSizingRecommendationServiceTests.handlesCollidingPoolsUninstrumentedQuarkusNamedPoolsPreparationOnlySqlAndServiceFallback  # noqa: E501
def test_several_current_pools_under_one_name_get_no_counts():
    run = Sizing(QUIET, replace(QUIET, maximum=9))
    run.use(25)
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert "Several pools have this name" in pool["explanation"]
    assert pool["observed"]["completedCheckouts"] is None


@pytest.mark.parametrize(
    "doubt", [leases.FULL, leases.CONNECT_FAILED, leases.DETACHED, leases.SEEN_LATE], ids=lambda doubt: doubt[-12:]
)
def test_a_pool_at_which_a_wait_is_not_ruled_out_is_not_called_large_enough(doubt: str):
    run = Sizing(replace(QUIET, doubts=(doubt,)))
    run.use(25)
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert doubt in pool["explanation"]
    assert "does not report how long a checkout waited" in pool["explanation"]
    assert "earlier pool" not in pool["explanation"]


def test_without_the_exception_source_a_pool_is_not_called_large_enough():
    run = Sizing()
    run.journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True), sources=("http", "connection"))
    run.use(25)
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert "exceptions are not available" in pool["explanation"]


# --- one pool never takes another's evidence ---


# ported: PoolSizingRecommendationServiceTests.guardsNestedSelfDeadlockPoolNameCollisionsSmallQueueSamplesAndCredentialRedaction  # noqa: E501
def test_a_pool_never_takes_the_traffic_of_another():
    run = Sizing(QUIET, replace(QUIET, data_source="orders"))
    run.use(25, "orders")
    pools = run.sized()
    assert pools["db"]["observed"]["completedCheckouts"] == 0
    assert pools["orders"]["observed"]["completedCheckouts"] == 25


# ported: PoolSizingRecommendationServiceTests.usesExistingPoolsWithoutLazyInitSeparatesParallelFanOutFromNestingAndIsolatesPerPoolLeaks  # noqa: E501
def test_a_leak_says_to_shorten_the_holds_of_its_own_pool_only():
    opened = OpenConnections((), START, leaks=(Leak("db", None, 2),))
    run = Sizing(QUIET, replace(QUIET, data_source="clean"), opened=opened)
    run.use(25)
    run.use(25, "clean")
    pools = run.sized()
    assert pools["db"]["status"] == SHORTEN
    assert "2 connections of this pool were garbage-collected without close()" in pools["db"]["explanation"]
    assert pools["db"]["observed"]["staleOrIncomplete"] is True
    assert pools["clean"]["status"] == NO_RESIZE
    assert any("1 other data source" in text for text in pools["clean"]["limitations"])


def test_a_leak_of_a_pool_of_one_connection_is_reported():
    run = Sizing(replace(FULL, maximum=1, most=1), opened=OpenConnections((), START, leaks=(Leak("db", None, 1),)))
    run.use(3)
    pool = run.pool()
    assert pool["status"] == SHORTEN
    assert "1 connection of this pool was garbage-collected without close()" in pool["explanation"]


def test_the_leak_of_the_pool_in_use_is_told_from_those_of_earlier_ones():
    leaks = (Leak("db", 1, 3), Leak("db", 2, 1), Leak("orders", 3, 5))
    run = Sizing(replace(QUIET, number=2), opened=OpenConnections((), START, leaks=leaks))
    pool = run.pool()
    assert pool["status"] == SHORTEN
    assert "1 connection of this pool was garbage-collected without close()." in pool["limitations"]
    assert any(t.startswith("3 connections of earlier pools of this data source were") for t in pool["limitations"])
    assert not any("other data source" in t for t in pool["limitations"])


def test_a_leak_is_reported_when_the_pools_cannot_be_read():
    run = Sizing(opened=OpenConnections((), START, leaks=(Leak("db", 1, 1),)))
    run.names, run.pools = ("db",), Pools()
    assert "1 connection of this data source was garbage-collected without close()." in run.pool()["limitations"]


@pytest.mark.parametrize("incomplete", ["leak-records", "pool-events"])
def test_an_incomplete_record_hides_no_leak_full_pool_or_timeout(incomplete: str):
    unseen = (leases.UNSEEN,) if incomplete == "pool-events" else ()
    run = Sizing(
        replace(QUIET, data_source="leaky", doubts=unseen),
        replace(FULL, data_source="full", doubts=(leases.FULL, *unseen)),
        opened=OpenConnections((), START, leaks=(Leak("leaky", None, 1),), leaks_lost=incomplete == "leak-records"),
    )
    run.use(25, "full")
    run.request("GET /a", timeout())
    pools = run.sized()
    assert pools["leaky"]["status"] == SHORTEN
    assert pools["full"]["status"] == INSUFFICIENT
    assert "a pool was full at least once" in pools["full"]["explanation"]
    assert any("At least 1 checkout of this process timed out" in text for text in pools["full"]["limitations"])


# ported: PoolSizingRecommendationServiceTests.usesExistingPoolsWithoutLazyInitSeparatesParallelFanOutFromNestingAndIsolatesPerPoolLeaks  # noqa: E501
def test_several_connections_of_one_request_are_a_limitation_and_no_status():
    run = Sizing()
    for n in range(12):
        run.request("GET /fanout", connection(n * 200, 90), connection(n * 200 + 5, 80))
    pool = run.pool()
    assert pool["status"] == NO_RESIZE
    assert pool["observed"]["maxConcurrentConnectionsPerRequest"] == 2
    assert any("held 2 connections at the same time" in text for text in pool["limitations"])
    assert any("`asyncio.gather`" in text for text in pool["limitations"])


# --- the recording itself ---


# ported: PoolSizingRecommendationServiceTests.durableCompactionDuringPoolSizingReadStaysActiveWhileConcurrentClearFailsClosed  # noqa: E501
@pytest.mark.parametrize("moment", ["open_connections", "pool_facts"])
def test_a_recording_cleared_during_the_read_is_not_judged(moment: str):
    run = Sizing()
    run.use(25)
    answers: dict[str, Callable[[], object]] = {"open_connections": lambda: run.opened, "pool_facts": lambda: run.pools}

    def clearing() -> object:
        run.journal.discard()
        return answers[moment]()

    pool = run.pool(**{moment: clearing})
    assert pool["status"] == INSUFFICIENT
    assert pool["observed"]["captureActive"] is False
    assert "The runtime journal changed during this read. Refresh to try again." in pool["explanation"]


def test_a_recording_that_is_held_is_not_judged_and_resumed_it_stays_undecided():
    run = Sizing()
    run.use(25)
    run.journal.suspend()
    held = run.pool()
    assert held["observed"]["captureActive"] is False
    assert held["observed"]["staleOrIncomplete"] is True
    assert held["headline"].endswith("(capture paused).")
    assert "sharpit low-footprint disable" in held["validationSteps"][0]
    run.journal.resume()
    resumed = run.pool()
    assert resumed["observed"]["captureActive"] is True
    assert resumed["status"] == INSUFFICIENT


@pytest.mark.parametrize("off", ["flag", "panel"])
def test_a_disabled_sql_trace_is_named_before_a_paused_recording(off: str):
    """The order of BootUI's ``PoolSizingRecommendationService.evaluateCapture``."""
    run = Sizing()
    run.use(25)
    run.journal.suspend()
    if off == "flag":
        pool = run.pool(sql_capture=lambda: SqlCapture.not_recorded(PANEL_OFF))
        assert pool["explanation"] == PANEL_OFF
    else:
        pool = run.pool(panel_enabled=lambda panel: panel != "sql-trace")
        assert "The sql-trace panel, whose evidence this reads, is disabled." in pool["explanation"]
    assert pool["headline"].endswith("(capture inactive).")
    assert "sharpit low-footprint disable" not in " ".join(pool["validationSteps"])


def test_without_a_journal_the_pools_are_listed_and_not_judged():
    run = Sizing()
    service = InsightsService(None, pool_facts=lambda: run.pools, pool_names=lambda: ["db"])
    report = service.pool_sizing()
    assert report["runtimeInsightsAvailable"] is False
    pool = report["pools"][0]
    assert (pool["status"], pool["explanation"]) == (INSUFFICIENT, DISABLED)
    assert pool["currentMaximumPoolSize"] == 2


@pytest.mark.parametrize(("names", "present"), [(None, False), ([], True)], ids=["no-sqlalchemy", "no-engine"])
def test_a_report_without_pools_says_whether_there_is_a_pool_library(names: list[str] | None, present: bool):
    report = Sizing().service(pool_names=lambda: names).pool_sizing()
    assert report["poolLibraryPresent"] is present
    assert (report["total"], report["pools"]) == (0, [])
    assert report["framework"] == "fastapi"


@pytest.mark.parametrize("off", ["runtime-insights", None])
def test_the_report_says_whether_runtime_insights_can_be_read(off: str | None):
    report = Sizing().service(panel_enabled=lambda panel: panel != off).pool_sizing()
    assert report["runtimeInsightsAvailable"] is (off is None)


def test_a_timeout_links_the_observation_that_lists_the_pools():
    run = Sizing(FULL)
    run.use(3)
    assert run.pool()["runtimeInsightsObservationId"] is None
    run.request("GET /a", timeout())
    observation = run.pool()["runtimeInsightsObservationId"]
    assert observation == run.only()["id"]
    assert run.pool(panel_enabled=lambda p: p != "runtime-insights")["runtimeInsightsObservationId"] is None


# --- unknown is null ---


UNKNOWN_IN_POOL = ("simulated", "candidateMaximumPoolSize", "currentMinimumIdle")
UNKNOWN_OBSERVED = (
    "peakQueuedWaiters", "p99QueueWaitMs", "maxTimeoutWaitMs", "poolTimeoutFailures", "unclassifiedFailures",
)  # fmt: skip


def test_what_sqlalchemy_does_not_report_is_null_and_never_zero():
    run = Sizing(FULL)
    remote_hold(run)
    run.request("GET /a", timeout())
    pool = run.pool()
    assert [pool[key] for key in UNKNOWN_IN_POOL] == [None] * 3
    assert [pool["observed"][key] for key in UNKNOWN_OBSERVED] == [None] * 5
    assert pool["candidateIsLowerBound"] is False


def test_every_key_of_the_contract_is_present():
    run = Sizing()
    run.use(1)
    report = run.service().pool_sizing()
    assert list(report) == ["poolLibraryPresent", "framework", "runtimeInsightsAvailable", "total", "pools"]
    pool = report["pools"][0]
    assert list(pool) == [
        "beanName", "poolName", "canonicalDataSource", "implementation", "currentMaximumPoolSize",
        "currentMinimumIdle", "connectionTimeoutMs", "status", "candidateMaximumPoolSize", "candidateIsLowerBound",
        "headline", "explanation", "runtimeInsightsObservationId", "observed", "simulated", "configuration",
        "limitations", "validationSteps",
    ]  # fmt: skip
    assert list(pool["observed"]) == [
        "captureActive", "staleOrIncomplete", "completedCheckouts", "inFlightCheckouts", "poolTimeoutFailures",
        "connectionErrors", "unclassifiedFailures", "peakActiveConnections", "p99ActiveConnections",
        "meanActiveConnections", "peakQueuedWaiters", "p99QueueWaitMs", "maxTimeoutWaitMs", "nonSqlHoldPercent",
        "outboundCallHoldPercent", "maxConcurrentConnectionsPerRequest",
    ]  # fmt: skip


def test_the_names_and_limits_of_a_pool_are_those_of_the_pools_panel():
    pool = Sizing(replace(QUIET, maximum=15, timeout_ms=None)).pool()
    assert (pool["beanName"], pool["poolName"], pool["canonicalDataSource"]) == ("db", "db", "db")
    assert (pool["implementation"], pool["currentMaximumPoolSize"]) == ("SQLAlchemy", 15)
    assert pool["connectionTimeoutMs"] is None


def test_the_connections_in_use_are_measured_from_the_recorded_holds():
    opened = OpenConnections((Lease("db", 1, START + 90 * MS, None),), START + 100 * MS)
    run = Sizing(replace(QUIET, maximum=9, most=4), opened=opened)
    run.offer(connection(0, 50), connection(0, 25))
    observed = run.pool()["observed"]
    assert observed["peakActiveConnections"] == 4
    assert observed["meanActiveConnections"] == 0.85
    assert observed["p99ActiveConnections"] == 2
    assert (observed["completedCheckouts"], observed["inFlightCheckouts"]) == (2, 1)


def test_a_short_peak_does_not_move_the_ninety_ninth_percentile():
    run = Sizing()
    run.offer(connection(0, 1000), connection(500, 5))
    assert run.pool()["observed"]["p99ActiveConnections"] == 1


def test_a_peak_of_three_percent_of_the_time_is_in_the_ninety_ninth_percentile():
    run = Sizing()
    run.offer(connection(0, 1000), connection(500, 30))
    assert run.pool()["observed"]["p99ActiveConnections"] == 2


def test_many_open_connections_are_all_measured():
    held = tuple(Lease("db", 1, START + n, None) for n in range(10_000))
    run = Sizing(replace(QUIET, maximum=20_000), opened=OpenConnections(held, START + 20_000))
    observed = run.pool()["observed"]
    assert (observed["inFlightCheckouts"], observed["p99ActiveConnections"]) == (10_000, 10_000)
    assert observed["meanActiveConnections"] == 7500.25


@pytest.mark.parametrize("gap", ["cleared", "dropped", "suspended", "unobserved", "overflowed"])
def test_connections_in_use_are_unknown_when_the_record_has_gaps(gap: str):
    run = Sizing()
    run.use(2)
    if gap == "cleared":
        run.journal.discard()
        run.use(2)
    elif gap == "dropped":
        run.journal.count_dropped("connection")
    elif gap == "suspended":
        run.pools = replace(run.pools, gaps=(leases.SUSPENDED,))
    elif gap == "unobserved":
        run.pools = replace(run.pools, known=(replace(QUIET, doubts=(leases.UNSEEN,)),))
    else:
        run.opened = OpenConnections((), START, overflowed=True)
    observed = run.pool()["observed"]
    assert observed["meanActiveConnections"] is None
    assert observed["p99ActiveConnections"] is None


def test_more_open_connections_than_are_followed_make_the_report_incomplete():
    run = Sizing(opened=OpenConnections((), START, overflowed=True))
    run.use(25)
    pool = run.pool()
    assert pool["observed"]["staleOrIncomplete"] is True
    text = "In-flight open-connection tracking reached its 4,096-lease cap; active concurrency is a lower bound."
    assert text in pool["limitations"]


def test_after_an_eviction_only_the_time_without_a_lost_release_is_measured():
    """Ten connections were in use until 1 s; the journal keeps the releases of the last three."""
    run = Sizing(replace(QUIET, maximum=20))
    run.journal = RuntimeJournal(max_events=3, masker=Masker(Exposure.MASKED, True))
    run.offer(*(connection(0, 1_000) for _ in range(9)), connection(0, 2_000), connection(2_000, 1_000))
    pool = run.pool()
    assert pool["observed"]["meanActiveConnections"] == 1.0
    assert pool["observed"]["staleOrIncomplete"] is True
    assert any("evicted 8 older events and dropped 0" in text for text in pool["limitations"])


def test_connections_kept_only_for_their_long_hold_are_not_counted():
    run = Sizing(FULL)
    run.journal = crowded().journal
    assert run.pool()["observed"]["completedCheckouts"] == 4


def test_connections_kept_only_for_their_long_hold_do_not_move_the_connections_in_use():
    """The last connections are held for 5 ms of every 10 ms."""
    run = Sizing(FULL)
    run.journal = crowded().journal
    assert run.pool()["observed"]["meanActiveConnections"] == 0.5


def test_without_timed_sql_the_shares_of_the_hold_time_are_unknown():
    run = Sizing()
    run.use(3)
    observed = run.pool()["observed"]
    assert observed["nonSqlHoldPercent"] is None
    assert observed["outboundCallHoldPercent"] is None


def test_the_outbound_share_covers_http_and_ai_calls_and_is_unknown_without_one():
    run = Sizing()
    run.request("GET /a", connection(0, 100), spent("sql", 0, 50))
    assert run.pool()["observed"]["nonSqlHoldPercent"] == 50
    assert run.pool()["observed"]["outboundCallHoldPercent"] is None
    run.request("GET /b", connection(200, 100), spent("sql", 200, 50), spent("ai", 260, 20))
    assert run.pool()["observed"]["outboundCallHoldPercent"] == 10
    run.request("GET /c", connection(400, 200), spent("sql", 400, 50), spent("rest-client", 460, 60))
    assert run.pool()["observed"]["outboundCallHoldPercent"] == 20
    assert not any("outbound HTTP calls" in text for text in run.pool()["limitations"])


def test_without_the_source_of_http_calls_the_outbound_share_says_it_covers_ai_calls_only():
    run = Sizing()
    run.journal = RuntimeJournal(sources=("http", "sql", "connection", "ai"), masker=Masker(Exposure.MASKED, True))
    run.request("GET /a", connection(0, 100), spent("sql", 0, 50), spent("ai", 60, 20))
    said = "Outbound HTTP calls are not recorded, so the share of the hold time in outbound calls covers AI calls only."
    assert said in run.pool()["limitations"]


def test_connections_outside_any_request_leave_the_connections_per_request_unknown():
    run = Sizing()
    run.offer(connection(0, 5))
    assert run.pool()["observed"]["maxConcurrentConnectionsPerRequest"] is None


def test_failed_connects_are_counted_apart():
    run = Sizing()
    run.use(3)
    run.offer(failure())
    pool = run.pool()
    assert (pool["observed"]["completedCheckouts"], pool["observed"]["connectionErrors"]) == (3, 1)
    assert "Excluded 1 failed connect from the checkouts." in pool["limitations"]


def test_connections_without_a_name_leave_the_counts_of_an_unused_pool_unknown():
    run = Sizing()
    run.offer({**connection(0, 5), "dataSource": None})
    pool = run.pool()
    assert pool["observed"]["completedCheckouts"] is None
    assert any("1 connection event had no data source name" in text for text in pool["limitations"])


def test_checkouts_without_a_name_are_said_to_be_recorded_and_not_assigned():
    run = Sizing()
    run.offer(*({**connection(n * 10, 5), "dataSource": None} for n in range(30)))
    pool = run.pool()
    assert "No checkout was recorded" not in pool["explanation"]
    assert "30 connection events were recorded" in pool["explanation"]
    assert "cannot be assigned to this pool" in pool["explanation"]
    assert pool["headline"].endswith("(checkouts that cannot be assigned to a pool).")


# --- the texts ---


def test_the_configuration_names_the_arguments_and_no_property():
    configuration = Sizing().pool()["configuration"]
    assert configuration["framework"] == "fastapi"
    assert configuration["mappingVerified"] is False
    assert (configuration["propertyKey"], configuration["snippet"]) == (None, None)
    assert "`create_engine(pool_size=…, max_overflow=…)`" in configuration["mappingNote"]
    assert "restart" in configuration["reloadRequirement"]


@pytest.mark.parametrize("used", [0, 25])
def test_the_limits_of_the_report_are_always_stated(used: int):
    run = Sizing()
    run.use(used)
    limitations = " ".join(run.pool()["limitations"])
    assert "This process only: every worker process has a pool of its own" in limitations
    assert "workers × this maximum" in limitations
    assert "`DB-POOL-002`, which also counts one process" in limitations
    assert "does not report how long a checkout waited" in limitations
    assert "`asyncpg.create_pool`" in limitations


def test_a_doubt_about_an_earlier_pool_is_named_as_that_pools():
    run = Sizing(replace(QUIET, maximum=9), replace(QUIET, current=False, number=1, doubts=(leases.FULL,)))
    run.use(25)
    pool = run.pool()
    assert pool["status"] == INSUFFICIENT
    assert "at an earlier pool of this data source, a pool was full at least once" in pool["explanation"]


def test_a_database_on_this_machine_is_a_limitation():
    assert any("shared host CPU" in t for t in Sizing(replace(QUIET, local=True)).pool()["limitations"])


def test_what_the_sql_capture_misses_is_a_limitation():
    run = Sizing()
    run.use(1)
    pool = run.pool(sql_capture=lambda: SqlCapture.recorded_except("sqlite3 is not recorded."))
    assert "sqlite3 is not recorded." in pool["limitations"]


@pytest.mark.parametrize("shorten", [True, False])
def test_the_next_steps_never_propose_a_larger_pool(shorten: bool):
    run = Sizing(opened=OpenConnections((), START, leaks=(Leak("db", None, 1),) if shorten else ()))
    run.use(25)
    steps = " ".join(run.pool()["validationSteps"])
    assert ("before raising the pool size" in steps) is shorten
    assert ("Keep the pool size unchanged" in steps) is not shorten


def test_a_secret_in_a_route_is_masked_and_withheld_with_the_text_at_metadata_only():
    secret = "sk_" + "live_" + "a1B2" * 6
    run = Sizing(FULL)
    run.request(f"GET /pay/{secret}", connection(0, 100), spent("sql", 1, 5))
    run.request("GET /a", timeout())
    assert run.pool()["status"] == SHORTEN
    assert secret not in json.dumps(run.service().pool_sizing())
    service = run.service()
    service._mask = Masker(Exposure.METADATA_ONLY, True).mask_text
    withheld = service.pool_sizing()["pools"][0]
    assert withheld["explanation"] is None
    assert "The explanation is withheld under METADATA_ONLY exposure." in withheld["limitations"]


def test_partial_sql_capture_does_not_blame_non_sql_hold_time() -> None:
    run = Sizing(replace(FULL, maximum=5, most=5))
    run.request("GET /a", connection(0, 100, statements=None), spent("sql", 1, 1), timeout())
    capture = lambda: SqlCapture.recorded_except("One engine is not traced.")  # noqa: E731
    pool = run.pool(sql_capture=capture)
    assert pool["status"] == INSUFFICIENT
    assert pool["observed"]["nonSqlHoldPercent"] is None
    report = run.service(sql_capture=capture).report()
    demand = next(o for o in report["observations"] if o["kind"] == "pool-demand")
    assert not any("outside SQL execution" in item for item in demand["whatToCheck"])
