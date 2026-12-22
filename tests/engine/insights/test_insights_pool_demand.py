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
from sharpit.engine.sqla.leases import Doubt, Lease, OpenConnections, PoolFacts, Pools, Reason
from sharpit.engine.tools import COMMANDS

KIND = "pool-demand"
MS = 1_000_000
START = 1_000 * MS  # the first recorded checkout
Row = dict[str, Any]

UNKNOWN_POOL = "Unknown connection pool"

QUIET = PoolFacts(data_source="db", maximum=2, timeout_ms=30_000, doubt=None)


def doubted(
    reasons: dict[Reason, int], facts: PoolFacts = QUIET, *, after_ms: int = 0, until_ms: int = 1, **changes: Any
) -> PoolFacts:
    """``facts`` of a pool at which a caller may have waited."""
    return replace(facts, doubt=Doubt(after_ms, until_ms, reasons), **changes)


FULL = doubted({"was-full": START + MS})  # every slot was taken when the timeouts below were recorded


def connection(at_ms: float, held_ms: float, *, statements: int = 1, name: str = "db") -> Row:
    return {
        "source": "connection", "epochMillis": 1, "durationNanos": int(held_ms * MS), "traceId": None,
        "thread": "worker-1", "failedOrSlow": False, "dataSource": name, "waitNanos": 0, "statements": statements,
        "checkoutNanos": START + int(at_ms * MS),
    }  # fmt: skip


def failure(name: str | None = "db") -> Row:
    return {
        "source": "connection", "epochMillis": 1, "durationNanos": 0, "traceId": None, "thread": "worker-1",
        "failedOrSlow": True, "dataSource": name, "waitNanos": None, "failed": True,
        "exceptionClass": "sqlalchemy.exc.OperationalError", "sqlState": "08001",
    }  # fmt: skip


def timeout(exception_class: str = "sqlalchemy.exc.TimeoutError", *causes: str, at_ms: int = 1) -> Row:
    return {
        "source": "exception", "epochMillis": at_ms, "traceId": None, "exceptionClass": exception_class,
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
    def __init__(self, *pools: PoolFacts, opened: OpenConnections | None = None, **known: Any) -> None:
        self.journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True))
        self.pools = Pools({facts.data_source or "": facts for facts in (pools or (QUIET,))}, **known)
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


def test_a_pool_that_was_never_full_is_proven_free_of_waits():
    run = Run()
    run.request("GET /a", connection(0, 5))
    check, measured = run.check(), run.measured()
    assert (measured.waits, measured.unknown_because) == ("none", ())
    assert (check["status"], check["eligibleRequests"], check["findings"]) == ("EVALUATED", 1, 0)
    assert "1 data source never had every connection in use" in check["reason"]


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        (doubted({"was-full": START + MS}), "was-full"),
        (doubted({"detached": START + MS}), "detached"),
        (doubted({"connect-failed": START + MS}), "connect-failed"),
        (doubted({"not-followed": START + MS}), "not-followed"),
        (doubted({"unknown-pool": START + MS}, maximum=None, timeout_ms=None), "unknown-pool"),
        (replace(QUIET, data_source="another"), "unregistered"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_wait_that_cannot_be_ruled_out_is_unknown_and_never_reported_as_none(facts: PoolFacts, reason: str):
    """BootUI's evaluator fed with SQLAlchemy's zero waits would call each of these pools healthy."""
    run = Run(facts)
    run.request("GET /a", *(connection(n, 5) for n in range(30)))
    check, measured = run.check(), run.measured()
    assert (measured.waits, measured.unknown_because) == ("unknown", (reason,))
    assert (check["status"], check["eligibleRequests"], check["findings"]) == ("INSUFFICIENT", 0, 0)
    assert "whether a checkout waited is unknown (SQLAlchemy does not report it)" in check["reason"]
    assert "never had every connection in use" not in check["reason"]


def test_what_happened_to_the_pool_before_the_first_checkout_can_have_waited_does_not_count():
    early = START - 100 * MS - 1
    reasons: dict[Reason, int] = {
        "not-followed": early, "was-full": early, "detached": early, "connect-failed": early,
    }  # fmt: skip
    run = Run(doubted(reasons, timeout_ms=100))
    run.request("GET /a", connection(0, 5))
    assert run.measured().waits == "none"


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        (doubted({"was-full": START - 100 * MS}, timeout_ms=100), "was-full"),
        (doubted({"detached": START - 100 * MS}, timeout_ms=100), "detached"),
        (doubted({"connect-failed": START - 100 * MS}, timeout_ms=100), "connect-failed"),
        (doubted({"not-followed": START - 99 * MS}, timeout_ms=100), "not-followed"),
        (doubted({"was-full": 1}, timeout_ms=None), "was-full"),
        (doubted({"not-followed": 1}, timeout_ms=None), "not-followed"),
    ],
    ids=["full", "detached", "connect-failed", "not-followed", "full-no-timeout", "not-followed-no-timeout"],
)
def test_the_first_recorded_checkout_may_have_waited_one_pool_timeout_before_it(facts: PoolFacts, reason: str):
    """Its wait began before the checkout was recorded; without a pool timeout it can have begun at any time."""
    run = Run(facts)
    run.request("GET /a", connection(0, 5))
    measured = run.measured()
    assert (measured.waits, measured.unknown_because) == ("unknown", (reason,))


def test_a_pool_proven_free_of_waits_is_a_complete_check_for_an_agent():
    run = Run()
    run.request("GET /a", connection(0, 5))
    listed = agent_list(run.service().report(), None, None, Steps(COMMANDS))
    assert KIND in listed["evaluatedChecks"]


def test_a_pool_that_cannot_be_judged_is_never_a_complete_check_for_an_agent():
    run = Run(QUIET, replace(FULL, data_source="reports"))
    run.request("GET /a", connection(0, 5), connection(0, 5, name="reports"))
    listed = agent_list(run.service().report(), None, None, Steps(COMMANDS))
    assert KIND not in listed["evaluatedChecks"]


def test_a_pool_without_a_queue_never_makes_a_checkout_wait():
    run = Run(replace(QUIET, maximum=None, timeout_ms=None))
    run.request("GET /a", connection(0, 5))
    assert run.measured().waits == "none"


# ported: PoolDemandTests.deduplicatesOpenAndCompletedLeasesWithholdsOverlappingSqlAndDoesNotForceGrowthWhenP99MeetsTarget  # noqa: E501
def test_a_recorded_pool_timeout_is_reported_as_a_minimum_with_the_pools_limits():
    run = Run(FULL)
    slow = run.request("GET /slow", connection(0, 40), connection(50, 60))
    starved = run.request("GET /starved", timeout())
    row = run.only()
    assert row["subject"] == "db"
    assert row["sentence"] == (
        "`db`: at least 1 checkout timed out, with the pool limited to 2 connections and a pool timeout of 30000 ms."
    )
    assert (row["status"], row["eligible"], row["affected"]) == ("OBSERVED", 2, 1)
    assert row["exemplarRequestIds"] == [starved, slow]
    assert run.measured().waits == "timed-out"
    assert run.measured().timeouts == 1


def test_the_evidence_rows_put_the_routes_that_timed_out_first_and_name_no_wait():
    run = Run(FULL)
    run.request("GET /a", connection(0, 4), connection(10, 6), connection(20, 8))
    run.request("GET /z", timeout(), connection(30, 2))
    run.offer(timeout(), timeout())
    detail = run.service().insight(run.only()["id"])
    assert detail["columns"] == ["Route or source", "Checkouts", "Timeouts", "Median hold (ms)"]
    assert [row["cells"] for row in detail["rows"]] == [
        ["Unattributed / background", "2", "2", "—"],
        ["GET /z", "2", "1", "2.0"],
        ["GET /a", "3", "0", "6.0"],
    ]


def test_every_pool_that_had_the_name_is_judged():
    """``Engine.dispose()`` replaces the pool: the clean one says nothing about the waits at the one before."""
    run = Run(QUIET, others=(FULL,))
    run.request("GET /a", connection(0, 5))
    measured = run.measured()
    assert (measured.waits, measured.unknown_because) == ("unknown", ("was-full",))


@pytest.mark.parametrize(("forgotten_ns", "waits"), [(START - 100 * MS, "unknown"), (START - 100 * MS - 1, "none")])
def test_a_pool_whose_record_is_lost_leaves_the_waits_of_its_time_unknown(forgotten_ns: int, waits: str):
    run = Run(replace(QUIET, timeout_ms=100), forgotten_ns=forgotten_ns, forgotten_ms=1)
    run.request("GET /a", connection(0, 5))
    measured = run.measured()
    assert (measured.waits, measured.unknown_because) == (waits, ("forgotten",) if waits == "unknown" else ())


def test_a_timeout_that_could_belong_to_two_pools_names_no_owner_and_lists_both():
    run = Run(FULL, replace(FULL, data_source="reports"), replace(QUIET, data_source="idle"))
    run.request("GET /a", connection(0, 5), connection(0, 5, name="idle"))
    starved = run.request("GET /b", timeout())
    run.offer(timeout())
    row, measured = run.only(), run.measured()
    assert (row["subject"], row["eligible"], row["affected"]) == (UNKNOWN_POOL, 1, 1)
    assert row["sentence"] == (
        "At least 2 checkouts timed out, and which connection pool it was is not known. Not excluded: `db`, `reports`."
    )
    assert row["exemplarRequestIds"] == [starved]
    assert (measured.waits, measured.unknown_because) == ("unknown", ("was-full", "unattributed-timeout"))
    assert run.measured("idle").waits == "none"
    detail = run.service().insight(row["id"])
    assert [cells["cells"] for cells in detail["rows"]] == [
        ["GET /b", "1", "1", "—"],
        ["Unattributed / background", "1", "1", "—"],
    ]


AT = 100_000  # when a timeout is recorded, epoch milliseconds
OWNER = doubted({"was-full": START}, until_ms=AT)


@pytest.mark.parametrize(
    ("other", "excluded"),
    [
        (QUIET, True),
        (doubted({"was-full": START}, after_ms=AT + 1, until_ms=AT + 2), True),
        (doubted({"was-full": START}, after_ms=AT, until_ms=AT + 2), False),
        (doubted({"was-full": START}, until_ms=AT - 90_000), False),
        (doubted({"was-full": START}, until_ms=AT, timeout_ms=None), True),
        (doubted({"unknown-pool": START}, until_ms=AT, timeout_ms=None), False),
        (doubted({"was-full": START}, until_ms=AT - 1_002, gone_ms=AT - 1_001), True),
        (doubted({"was-full": START}, until_ms=AT - 1_002, gone_ms=AT - 1_000), False),
    ],
    ids=[
        "never-full", "full-only-later", "full-from-then", "full-long-before", "never-times-out", "unknown-class",
        "gone", "gone-just-before",
    ],
)  # fmt: skip
@pytest.mark.parametrize("name", ["reports", None], ids=["registered", "unregistered"])
def test_a_timeout_is_named_only_when_the_evidence_excludes_every_other_pool(
    other: PoolFacts, excluded: bool, name: str | None
):
    """A pool that was full long before is not excluded: an exception can be recorded long after it was raised."""
    run = Run(OWNER, others=(replace(other, data_source=name),))
    run.request("GET /a", timeout(at_ms=AT))
    assert [row["subject"] for row in run.rows()] == ["db" if excluded else UNKNOWN_POOL]


@pytest.mark.parametrize(
    ("facts", "known", "subject"),
    [
        (OWNER, {}, "db"),
        (doubted({"was-full": START}, until_ms=AT - 31_000), {}, "db"),
        (doubted({"was-full": START}, until_ms=AT - 31_001), {}, UNKNOWN_POOL),
        (OWNER, {"followed_ms": AT}, "db"),
        (OWNER, {"followed_ms": AT + 1}, UNKNOWN_POOL),
        (OWNER, {"forgotten_ms": AT - 1_001}, "db"),
        (OWNER, {"forgotten_ms": AT - 1_000}, UNKNOWN_POOL),
        (QUIET, {}, UNKNOWN_POOL),
    ],
    ids=[
        "full",
        "full-as-the-wait-began",
        "not-full-then",
        "followed",
        "not-followed-yet",
        "lost-before",
        "lost",
        "clean",
    ],
)
def test_a_timeout_has_no_owner_when_the_observed_pools_may_not_account_for_it(
    facts: PoolFacts, known: dict[str, int], subject: str
):
    """The caller waited 30 s, and the exception was recorded at most a moment after it was raised."""
    run = Run(facts, **known)
    run.request("GET /a", timeout(at_ms=AT))
    row = run.only()
    assert row["subject"] == subject
    assert ("a pool that sharpit did not observe" in row["sentence"]) is (subject == UNKNOWN_POOL)


def test_two_pools_of_one_data_source_are_one_owner():
    run = Run(OWNER, others=(replace(OWNER, gone_ms=AT),))
    run.request("GET /a", timeout(at_ms=AT))
    assert [row["subject"] for row in run.rows()] == ["db"]


def test_many_suspects_are_counted_past_the_first_ten():
    run = Run(OWNER, others=tuple(replace(OWNER, data_source=f"tenant{n}") for n in range(12)))
    run.request("GET /a", timeout(at_ms=AT))
    assert run.only()["sentence"].endswith("`tenant5`, `tenant6`, 3 other data sources.")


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
    assert run.measured().timeouts == timeouts


def test_another_exception_is_not_a_pool_timeout():
    run = Run(FULL)
    run.request("GET /a", connection(0, 5), timeout("builtins.TimeoutError"), timeout("asyncio.TimeoutError"))
    assert (run.rows(), run.measured().timeouts) == ([], 0)


def test_a_failed_connect_is_excluded_from_the_timeouts():
    run = Run(FULL)
    run.request("GET /a", connection(0, 5), failure(), timeout())
    measured, row = run.measured(), run.only()
    assert (measured.timeouts, measured.connect_errors, measured.completed) == (1, 1, 1)
    assert "Excluded 1 failed connect from the timeouts." in row["limitations"]


def test_events_that_name_no_data_source_are_counted_as_left_out():
    run = Run()
    run.request("GET /a", connection(0, 5), failure(None))
    assert "1 connection event had no data source name or checkout time" in run.check()["reason"]


# ported: PoolDemandTests.deduplicatesOpenAndCompletedLeasesWithholdsOverlappingSqlAndDoesNotForceGrowthWhenP99MeetsTarget  # noqa: E501
def test_a_lease_read_open_and_recorded_as_released_is_counted_once():
    leases = (Lease("db", 1, START, None), Lease("db", 1, START + 2 * MS, None))
    run = Run(opened=OpenConnections(leases, START + 10 * MS))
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
    assert run.only()["whatToCheck"][0] == (
        "Connections spent 82% of their SQL-qualified hold time outside SQL execution (led by `GET /orders/quote`; "
        "including outbound remote/AI calls; check the Transactions panel to shorten lease time before growing the "
        "pool)."
    )
    assert any("Outbound HTTP calls are not recorded" in text for text in run.only()["limitations"])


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
