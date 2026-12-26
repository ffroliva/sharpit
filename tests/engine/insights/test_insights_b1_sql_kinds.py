from __future__ import annotations

from typing import Any

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.transaction_journal import event_packet as build_tx_event
from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.collectors.insights.sql_readability import read_statement
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext.constants import UNSUPPORTED_STATEMENT
from sharpit.engine.tools import COMMANDS
from sharpit.settings_registry import JOURNAL_SOURCES

Row = dict[str, object]


def sql(statement: str, completed: int = 20, duration: int = 1, batch: int = 1) -> Row:
    return {
        "source": "sql",
        "sql": statement,
        "traceId": None,
        "thread": "MainThread",
        "durationNanos": duration,
        "startedAt": completed - duration,
        "dataSource": None,
        "failed": False,
        "phase": None,
        "completedNanos": completed,
        "codePathStamp": 0,
        "provenance": "EXECUTION",
        "batchSize": batch,
        "callSite": "app.py:1",
    }


def tx(
    start: int,
    end: int,
    *,
    method: str = "OrderService.find",
    nested: bool = False,
    savepoint: bool = False,
    rolled_back: bool = False,
    thread: str = "MainThread",
) -> Row:
    event, _, _ = build_tx_event(
        epoch_millis=1_000,
        duration_nanos=-1 if start < 0 else end - start,
        trace_id=None,
        request_id=None,
        thread=thread,
        end_thread=None,
        failed_or_slow=rolled_back,
        method=method,
        rolled_back=rolled_back,
        nested=nested,
        savepoint=savepoint,
        start_nanos=start,
        fail_cls=None,
        begun=True,
        boundary_known=True,
    )
    return dict(event)


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED, sources: tuple[str, ...] | None = None) -> None:
        self.journal = RuntimeJournal(sources=sources, masker=Masker(exposure, True))
        self.requests = 0

    def request(self, *children: Row, route: str = "/api/orders") -> None:
        self.requests += 1
        request_id = f"r{self.requests}"
        info = RequestInfo(request_id, "ctx", "GET", route, None, 0, 30_000_000)
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        self.journal.offer(http_event(info, [], 1_000_000, 200, route))

    def findings(self, kind: str) -> list[dict[str, Any]]:
        return [row for row in InsightsService(self.journal).report()["observations"] if row["kind"] == kind]


# ported: RuntimeInsightsServiceTests.repeatedSelectsAfterAParentStatementAreObservedOnceThreeRequestsShowThem


def test_repeated_selects_report_repeated_shape_and_mask_secret_literals() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            sql("select id from orders"),
            *(sql("select id from items where api_token = 'secret-abc'") for _ in range(5)),
        )
    findings = run.findings("repeated-selects")
    assert len(findings) == 1
    assert findings[0]["status"] == "OBSERVED"
    assert "secret-abc" not in str(findings[0])


# derived: route denominator and all-zero timing edge cases


def test_repeated_selects_order_events_by_monotonic_start_before_grouping() -> None:
    run = Run()
    # Parent is published last but starts before the repeated SELECTs.
    run.request(
        sql("select id from items", 30, 10),
        sql("select id from items", 40, 10),
        sql("select id from items", 50, 10),
        sql("select id from items", 60, 10),
        sql("select id from items", 70, 10),
        sql("select id from orders", 20, 10),
    )
    assert run.findings("repeated-selects")


# derived: eligible route requests, not affected requests, are the denominator
def test_repeated_selects_denominator_includes_single_select_requests() -> None:
    run = Run()
    for _ in range(3):
        run.request(sql("select id from orders"), *(sql("select id from items") for _ in range(5)))
    for _ in range(5):
        run.request(sql("select id from orders"))
    finding = run.findings("repeated-selects")[0]
    assert "3 of 8 requests" in finding["sentence"]
    assert finding["eligible"] == 8


# derived: all-zero durations are known but unmeasured, so the floor cannot hide them
def test_repeated_selects_zero_time_is_unmeasured_and_not_under_floor() -> None:
    run = Run(Exposure.FULL)
    run.request(sql("select id from orders"), *(sql("select id from items", duration=0) for _ in range(5)))
    finding = run.findings("repeated-selects")[0]
    assert "Total repeat time is unmeasured: every execution was recorded as 0." in finding["limitations"]
    assert not any("left out of the default agent list" in x for x in finding["limitations"])


# derived: measured repeats under 50 ms and ten executions carry the default-list floor
def test_repeated_selects_marks_cheap_insufficient_finding_under_floor() -> None:
    run = Run(Exposure.FULL)
    run.request(
        sql("select id from orders"),
        *(sql("select id from items") for _ in range(5)),
    )
    finding = run.findings("repeated-selects")[0]
    assert any("left out of the default agent list" in x for x in finding["limitations"])
    listed = agent_list(InsightsService(run.journal).report(), None, None, Steps(COMMANDS))
    assert not any(row["kind"] == "repeated-selects" for row in listed["observations"])


# derived: only negative or missing durations are unknown
def test_repeated_selects_negative_and_missing_durations_are_unknown() -> None:
    run = Run(Exposure.FULL)
    rows = [sql("select id from orders"), *(sql("select id from items", duration=-1) for _ in range(3))]
    missing = sql("select id from items")
    del missing["durationNanos"]
    run.request(*rows, missing, sql("select id from items", duration=-1))
    finding = run.findings("repeated-selects")[0]
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["rows"][0]["cells"][2] == "unknown"
    assert "Total repeat time is unknown." in finding["limitations"]


# derived: the unsupported-database SQL placeholder is counted as unreadable evidence
def test_repeated_selects_reports_unsupported_sql_as_uncounted() -> None:
    run = Run()
    run.request(sql("select id from orders"), *(sql(UNSUPPORTED_STATEMENT) for _ in range(5)))
    report = InsightsService(run.journal).report()
    check = next(row for row in report["checks"] if row["kind"] == "repeated-selects")
    assert "unsupported-database placeholder" in check["reason"]


# derived: route denominator and all-zero timing edge cases
def test_repeated_selects_counts_all_route_requests_and_formats_zero_time() -> None:
    run = Run(Exposure.FULL)
    for _ in range(3):
        run.request(sql("select id from orders"), *(sql("select id from items", duration=0) for _ in range(5)))
    finding = run.findings("repeated-selects")[0]
    assert "3 of 3 requests" in finding["sentence"]
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["rows"][0]["cells"][2] == "0.0"
    assert detail["columns"][-2:] == ["Phase", "In transaction"]
    assert detail["rows"][0]["cells"][-2:] == ["unknown", "no"]
    assert finding["whatToCheck"] == [
        "Open an exemplar request in Live Activity and check whether each repeat loads the children of one row the "
        "first statement returned (a possible N+1), or runs independent lookups.",
        "If it does, load them with one statement, such as a join or an IN list, in SQL Trace's call site.",
    ]
    assert "Total repeat time is unmeasured: every execution was recorded as 0." in finding["limitations"]


# ported: RuntimeInsightsServiceTests.repeatedSelectsAfterAParentStatementAreObservedOnceThreeRequestsShowThem
def test_repeated_selects_insufficient_sentence_uses_threshold_and_bootui_pluralization() -> None:
    for extra in (0, 4):
        run = Run()
        run.request(sql("select id from orders"), *(sql("select id from items") for _ in range(5)))
        for _ in range(extra):
            run.request(sql("select id from orders"))
        finding = run.findings("repeated-selects")[0]
        assert finding["sentence"] == (
            "`GET /api/orders`: 1 of 3 requests needed to report `select id from items` repeated 5 or more times."
        )


# derived: BootUI's insufficient threshold count is independent of the route denominator
def test_repeated_selects_insufficient_sentence_counts_needed_requests() -> None:
    run = Run()
    run.request(sql("select id from orders"), *(sql("select id from items") for _ in range(5)))
    for _ in range(4):
        run.request(sql("select id from orders"))
    finding = run.findings("repeated-selects")[0]
    assert finding["sentence"] == (
        "`GET /api/orders`: 1 of 3 requests needed to report `select id from items` repeated 5 or more times."
    )


# derived: every executed event takes BootUI's first slot before SQL readability and failure checks
def test_repeated_selects_unreadable_executed_statement_can_be_parent() -> None:
    run = Run(Exposure.FULL)
    parent = sql("select id from orders union select id from customers")
    parent["failed"] = True
    run.request(parent, *(sql("select id from items") for _ in range(5)))
    assert run.findings("repeated-selects")


# derived: the displayed call site is the most frequent among the repeats
def test_repeated_selects_shows_the_most_frequent_call_site() -> None:
    run = Run(Exposure.FULL)
    children = [sql("select id from orders")]
    sites = ["rare.py:1", "common.py:2", "common.py:2", "common.py:2", "other.py:3", "common.py:2"]
    for site in sites:
        child = sql("select id from items")
        child["callSite"] = site
        children.append(child)
    run.request(*children)
    finding = run.findings("repeated-selects")[0]
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["rows"][0]["cells"][3] == "common.py:2"


# derived: unbatched unknown count includes only possible writes
def test_unbatched_unknown_count_ignores_unreadable_reads_and_batched_inserts() -> None:
    run = Run()
    statements = [sql("select id from users where api_token = 'secret-value'") for _ in range(20)] + [
        sql("insert into x values (?)", batch=2) for _ in range(10)
    ]
    run.request(*statements)
    report = InsightsService(run.journal).report()
    check = next(row for row in report["checks"] if row["kind"] == "unbatched-write-loop")
    reason = check["reason"] or ""
    assert "unreadable SQL" not in reason
    assert "no recorded batch size" not in reason


# ported: UnbatchedWriteLoopTests.aSingleQualifyingRequestIsInsufficient
def test_unbatched_insufficient_sentence_uses_threshold_for_one_and_five_route_requests() -> None:
    for extra in (0, 3):
        run = Run()
        run.request(*(sql("insert into orders values (?)") for _ in range(10)))
        for _ in range(extra):
            run.request(sql("insert into orders values (?)"))
        finding = run.findings("unbatched-write-loop")[0]
        assert finding["sentence"] == (
            "`GET /api/orders`: 1 of 2 requests needed to report `insert into orders values (?)` run 10 or more times "
            "without a DBAPI batch."
        )


# ported: UnbatchedWriteLoopTests.anExecutedWriteWithUnknownBatchSizeIsNeverCountedAndTheCheckSaysSo
def test_unbatched_unknown_reason_uses_bootui_singular_and_plural() -> None:
    for count, phrase in (
        (1, "1 executed write had no recorded batch size, so it is not counted as unbatched."),
        (5, "5 executed writes had no recorded batch size, so they are not counted as unbatched."),
    ):
        run = Run()
        run.request(*(sql("insert into orders values (?)", batch=0) for _ in range(count)))
        report = InsightsService(run.journal).report()
        check = next(row for row in report["checks"] if row["kind"] == "unbatched-write-loop")
        assert phrase in check["reason"]


# derived: route denominator includes requests that ran one insert
def test_unbatched_write_loop_uses_route_request_denominator_and_unknown_time() -> None:
    run = Run()
    for _ in range(2):
        writes = [sql("insert into orders values (?)", duration=-1) for _ in range(5)]
        missing = [sql("insert into orders values (?)") for _ in range(5)]
        for row in missing:
            del row["durationNanos"]
        run.request(*writes, *missing)
    for _ in range(3):
        run.request(sql("insert into orders values (?)"))
    finding = run.findings("unbatched-write-loop")[0]
    assert "2 of 5 requests" in finding["sentence"]
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["rows"][0]["cells"][3] == "unknown"
    assert "Total time is unknown." in finding["limitations"]


# ported: UnbatchedWriteLoopTests.aBatchNineSinglesAndAnUnbatchedReadAreNotLoops
def test_unbatched_write_loop_does_not_count_batch_larger_than_one() -> None:
    run = Run()
    for _ in range(2):
        run.request(
            *(sql("insert into orders values (?)") for _ in range(9)),
            sql("insert into orders values (?)", batch=10),
            sql("select * from audit where id = ?"),
        )
    assert not run.findings("unbatched-write-loop")


# ported: UnbatchedWriteLoopTests.anExecutedWriteWithUnknownBatchSizeIsNeverCountedAndTheCheckSaysSo
def test_unbatched_write_loop_batch_size_zero_is_uncounted() -> None:
    run = Run()
    for _ in range(2):
        run.request(*(sql("insert into orders values (?)", batch=0) for _ in range(10)))
    report = InsightsService(run.journal).report()
    assert any("no recorded batch size" in str(check) for check in report["checks"])


# derived: metadata-only exposure withholds request ids required by both SQL kinds
def test_sql_kinds_are_not_applicable_when_request_ids_are_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.request(sql("select id from orders"), *(sql("select id from items") for _ in range(10)))
    report = InsightsService(run.journal).report()
    statuses = {check["kind"]: check for check in report["checks"]}
    for kind in ("repeated-selects", "unbatched-write-loop"):
        assert statuses[kind]["status"] == "NOT_APPLICABLE"
        assert "Request ids are withheld" in statuses[kind]["reason"]


# ported: RuntimeInsightsServiceTests.repeatedSelectsNamePhaseAndTransactionAndTheDefaultListAppliesTheFiftyMillisecondFloor  # noqa: E501
def test_repeated_selects_name_the_transaction_column_yes_no_or_mixed() -> None:
    run = Run(Exposure.FULL)
    for _ in range(3):
        run.request(
            tx(100, 300),
            sql("select * from orders where id = ?", completed=50, duration=1_000_000),
            *(
                sql("select * from lines where order_id = ?", completed=150 + 10 * j, duration=1_000_000)
                for j in range(5)
            ),
            route="/api/orders/{id}",
        )
    run.request(
        sql("select * from orders where id = ?", completed=40, duration=10_000_000),
        *(sql("select * from lines where order_id = ?", completed=80 + 10 * j, duration=10_000_000) for j in range(5)),
        route="/api/outside",
    )
    run.request(
        tx(100, 200),
        sql("select * from orders where id = ?", completed=50, duration=1_000_000),
        *(sql("select * from lines where order_id = ?", completed=120 + 10 * j, duration=1_000_000) for j in range(3)),
        *(sql("select * from lines where order_id = ?", completed=250 + 10 * j, duration=1_000_000) for j in range(2)),
        route="/api/mixed",
    )

    by_route = {row["subject"]: row for row in run.findings("repeated-selects")}
    inside_rows = InsightsService(run.journal).insight(str(by_route["GET /api/orders/{id}"]["id"]))["rows"]
    assert all(row["cells"][-2:] == ["unknown", "yes"] for row in inside_rows)

    outside_rows = InsightsService(run.journal).insight(str(by_route["GET /api/outside"]["id"]))["rows"]
    assert all(row["cells"][-2:] == ["unknown", "no"] for row in outside_rows)

    mixed_rows = InsightsService(run.journal).insight(str(by_route["GET /api/mixed"]["id"]))["rows"]
    assert all(row["cells"][-2:] == ["unknown", "mixed"] for row in mixed_rows)


def test_the_cell_is_unknown_when_a_statement_cannot_be_placed_or_transaction_events_were_dropped() -> None:
    unplaced = Run(Exposure.FULL)
    unplaced.request(
        tx(100, 300),
        sql("select * from orders where id = ?", completed=50),
        *(sql("select * from lines where order_id = ?", completed=-1) for _ in range(5)),
    )
    unplaced_finding = unplaced.findings("repeated-selects")[0]
    unplaced_rows = InsightsService(unplaced.journal).insight(str(unplaced_finding["id"]))["rows"]
    assert unplaced_rows[0]["cells"][-1] == "unknown"

    without_tx = Run(Exposure.FULL, sources=tuple(s for s in JOURNAL_SOURCES if s != "transaction"))
    without_tx.request(
        sql("select * from orders where id = ?", completed=50),
        *(sql("select * from lines where order_id = ?", completed=100 + j) for j in range(5)),
    )
    without_tx_finding = without_tx.findings("repeated-selects")[0]
    without_tx_rows = InsightsService(without_tx.journal).insight(str(without_tx_finding["id"]))["rows"]
    assert without_tx_rows[0]["cells"][-1] == "unknown"

    dropped = Run(Exposure.FULL)
    dropped.request(
        tx(100, 300),
        sql("select * from orders where id = ?", completed=50),
        *(sql("select * from lines where order_id = ?", completed=150 + j) for j in range(5)),
    )
    dropped.journal.count_dropped("transaction")
    dropped_finding = dropped.findings("repeated-selects")[0]
    assert (
        "Transaction events were dropped, so whether repeats ran inside one is unknown."
        in dropped_finding["limitations"]
    )
    dropped_rows = InsightsService(dropped.journal).insight(str(dropped_finding["id"]))["rows"]
    assert dropped_rows[0]["cells"][-1] == "unknown"


def test_mixed_placement_reads_mixed() -> None:
    run = Run(Exposure.FULL)
    run.request(
        tx(100, 200),
        sql("select * from orders where id = ?", completed=50),
        *(sql("select * from lines where order_id = ?", completed=120 + j) for j in range(3)),
        *(sql("select * from lines where order_id = ?", completed=250 + j) for j in range(2)),
        route="/api/inside-outside",
    )
    run.request(
        tx(100, 200),
        sql("select * from orders where id = ?", completed=50),
        *(sql("select * from lines where order_id = ?", completed=120 + j) for j in range(4)),
        sql("select * from lines where order_id = ?", completed=-1),
        route="/api/inside-unplaced",
    )

    by_route = {row["subject"]: row for row in run.findings("repeated-selects")}
    for subject in ("GET /api/inside-outside", "GET /api/inside-unplaced"):
        rows = InsightsService(run.journal).insight(str(by_route[subject]["id"]))["rows"]
        assert rows[0]["cells"][-1] == "mixed"


def test_repeated_selects_read_unknown_when_a_write_ran_on_an_unwindowed_thread() -> None:
    run = Run(Exposure.FULL)
    run.request(
        tx(100, 300, thread="asyncio-loop"),
        {**sql("select * from orders where id = ?", completed=110), "thread": "asyncio-loop"},
        {**sql("insert into audit values (?)", completed=120), "thread": "AnyIO worker thread"},
        *(
            {**sql("select * from lines where order_id = ?", completed=130 + j), "thread": "asyncio-loop"}
            for j in range(5)
        ),
    )

    finding = run.findings("repeated-selects")[0]
    rows = InsightsService(run.journal).insight(str(finding["id"]))["rows"]
    assert rows[0]["cells"][-1] == "unknown"


def test_read_statement_requires_a_keyword_boundary_after_select() -> None:
    assert read_statement("/* trace */ SELECT id from orders").is_select is True
    assert read_statement("-- note\nselect(1)").is_select is True
    assert read_statement("select").is_select is True
    assert read_statement("selectx from orders").is_select is False
    assert read_statement("select_data(…").is_select is False
    assert read_statement("/* trace */ select_into_orders(?)").is_select is False
    assert read_statement("select1 from orders").is_select is False
    assert read_statement("select$fn()").is_select is False


def test_repeated_selects_ignores_statements_that_only_share_the_select_prefix() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            sql("select id from orders"),
            *(sql("select_into_orders(?)") for _ in range(5)),
            *(sql("selectx from items") for _ in range(5)),
            route="/api/non-select",
        )
        run.request(
            sql("select id from orders"),
            *(sql("select id from items") for _ in range(5)),
            route="/api/real-select",
        )
    subjects = [row["subject"] for row in run.findings("repeated-selects")]
    assert subjects == ["GET /api/real-select"]


# ported: RuntimeInsightsServiceTests.repeatedSelectsAfterAParentStatementAreObservedOnceThreeRequestsShowThem
def test_repeated_selects_report_standalone_loops_from_a_recorded_call_site_and_skip_fast_or_unattributed_ones() -> (
    None
):
    run = Run(Exposure.FULL)
    for _ in range(3):
        run.request(*(sql("select * from items where id = ?") for _ in range(6)), route="/api/batch")
        run.request(*(sql("select * from items where id = ?") for _ in range(4)), route="/api/few")
        no_site = [{**sql("select * from items where id = ?"), "callSite": ""} for _ in range(6)]
        run.request(*no_site, route="/api/no-site")

    by_route = {row["subject"]: row for row in run.findings("repeated-selects")}
    assert list(by_route) == ["GET /api/batch"]
    batch = by_route["GET /api/batch"]
    assert batch["status"] == "OBSERVED"
    assert "`GET /api/batch` ran `select * from items where id = ?` 5 or more times" in batch["sentence"]
    assert "without a preceding SQL query" in batch["sentence"]
    assert "3 of 3 requests, up to 6 times in one." in batch["sentence"]
    assert "WHERE ... IN (...)" in batch["whatToCheck"][0]
    assert "`app.py:1`" in batch["whatToCheck"][0]


# ported: RuntimeInsightsServiceTests.repeatedSelectsDistinguishStandaloneLoopsFromThoseWithAPrecedingStatementOnTheSameRoute  # noqa: E501
def test_repeated_selects_distinguish_standalone_loops_from_preceded_ones_on_the_same_route() -> None:
    run = Run(Exposure.FULL)
    lookup = "/* Order.find */ SELECT * from orders where id = ?"
    run.request(sql("select * from customers"), *(sql(lookup) for _ in range(5)), route="/orders")
    run.request(*(sql(lookup) for _ in range(5)), route="/orders")
    run.request(*(sql(lookup) for _ in range(5)), route="/orders")
    run.request(*(sql("select_into_orders(?)") for _ in range(5)), route="/other")

    by_route = {row["subject"]: row for row in run.findings("repeated-selects")}
    assert list(by_route) == ["GET /orders"]
    mixed = by_route["GET /orders"]
    assert mixed["affected"] == 3
    assert "1 with a preceding statement" in mixed["sentence"]
    assert "2 without" in mixed["sentence"]
    assert "N+1" in " ".join(mixed["whatToCheck"])
    assert "standalone" in " ".join(mixed["whatToCheck"])
    detail = InsightsService(run.journal).insight(str(mixed["id"]))
    context_col = detail["columns"].index("Preceding statement")
    assert sorted(row["cells"][context_col] for row in detail["rows"]) == ["no", "no", "yes"]


# ported: RuntimeInsightsServiceTests.threeCostlyRepeatedSelectsOverFiftyMillisAreObservedWhileFastOnesAreNot
def test_three_costly_repeated_selects_over_fifty_millis_are_observed_while_fast_ones_are_not() -> None:
    run = Run(Exposure.FULL)
    for _ in range(3):
        run.request(
            *(sql("select * from heavy_view where region = ?", duration=20_000_000) for _ in range(3)),
            route="/api/reports/heavy",
        )
        run.request(
            sql("select 1"),
            *(sql("select * from fast_view where region = ?", duration=1_000_000) for _ in range(3)),
            route="/api/reports/fast",
        )
        run.request(
            sql("select 1"),
            *(sql("select * from zero_view where region = ?", duration=0) for _ in range(3)),
            route="/api/reports/zero",
        )

    by_route = {row["subject"]: row for row in run.findings("repeated-selects")}
    assert list(by_route) == ["GET /api/reports/heavy"]
    heavy = by_route["GET /api/reports/heavy"]
    assert heavy["status"] == "OBSERVED"
    assert "3 or more times" in heavy["sentence"]
