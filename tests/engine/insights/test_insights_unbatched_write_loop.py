from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.transaction_journal import build_event as build_tx_event
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

KIND = "unbatched-write-loop"
ROUTE = "POST /api/orders"
INSERT = "insert into audit (order_id) values (?)"
Row = dict[str, object]


def sql(statement: str, batch_size: int = 1, completed_nanos: int = 20) -> Row:
    return {
        "source": "sql",
        "sql": statement,
        "traceId": None,
        "thread": "MainThread",
        "durationNanos": 1,
        "startedAt": 1,
        "dataSource": None,
        "failed": False,
        "phase": None,
        "completedNanos": completed_nanos,
        "codePathStamp": 0,
        "provenance": "EXECUTION",
        "batchSize": batch_size,
        "callSite": "app.py:1",
    }


def tx(
    start: int,
    end: int,
    *,
    method: str = "AuditService.log",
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
        failed_or_slow=rolled_back,
        method=method,
        rolled_back=rolled_back,
        nested=nested,
        savepoint=savepoint,
        start_nanos=start,
        error=None,
        begun=True,
        boundary_known=True,
    )
    return dict(event)


class Run:
    def __init__(self, sources: tuple[str, ...] | None = None, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(sources=sources, masker=Masker(exposure, True))
        self.requests = 0

    def request(self, *children: Row, method: str = "POST") -> None:
        self.requests += 1
        request_id = f"r{self.requests}"
        info = RequestInfo(request_id, "ctx", method, "/api/orders", None, 0, 30_000_000)
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        self.journal.offer(http_event(info, [], 1_000_000, 200, "/api/orders"))

    def report(self) -> Any:
        return InsightsService(self.journal).report()

    def observations(self) -> list[dict[str, Any]]:
        return [row for row in self.report()["observations"] if row["kind"] == KIND]


# ported: UnbatchedWriteLoopTests.aLoopOfSingleWritesInTwoRequestsIsReportedWithItsShapeCallSiteAndTime


def test_unbatched_write_loop_requires_ten_single_executions_in_two_requests() -> None:
    run = Run()
    statement = "update orders set status = 'pending' where api_token = 'secret-value-12345'"
    run.request(*(sql(statement) for _ in range(10)))
    run.request(
        *(sql("update orders set status = 'pending' where api_token = 'secret-value-98765'") for _ in range(10))
    )

    report = run.report()
    findings = [row for row in report["observations"] if row["kind"] == KIND]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["status"] == "OBSERVED"
    assert finding["sentence"] == (
        "`POST /api/orders` ran one write statement shape 10 or more times, each without a JDBC batch, "
        "in 2 of 2 requests, up to 10 times in one."
    )
    assert (
        "Counts executions the database ran with a batch size of one: a statement sent in a JDBC batch is not counted, "
        "and neither is one whose batch size is unknown." in finding["limitations"]
    )
    assert (
        "Executions ran outside every recorded transaction, so each autocommitted, and they are counted together "
        "per request." in finding["limitations"]
    )
    assert (
        "CTE-headed writes and procedure calls are not classified as writes, so no finding does not prove "
        "read-only behavior." in finding["limitations"]
    )
    assert "secret-value-12345" not in str(finding)
    assert "secret-value-98765" not in str(finding)
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert "secret-value-12345" not in str(detail)
    assert "secret-value-98765" not in str(detail)


# ported: UnbatchedWriteLoopTests.aBatchNineSinglesAndAnUnbatchedReadAreNotLoops


def test_unbatched_write_loop_does_not_count_nine_writes_or_reads() -> None:
    run = Run()
    run.request(*(sql("insert into orders (customer_id) values (?)") for _ in range(9)))
    run.request(*(sql("select id from orders") for _ in range(12)))

    assert not any(row["kind"] == KIND for row in run.report()["observations"])


# ported: UnbatchedWriteLoopTests.aBatchOfOneIsAnOrdinaryExecutionAndCounts


def test_batch_size_one_counts_as_unbatched() -> None:
    run = Run()
    statement = "insert into orders (id) values (?)"
    for _ in range(2):
        run.request(*(sql(statement, 1) for _ in range(10)))

    assert any(row["kind"] == KIND for row in run.report()["observations"])


# derived: zero durations have the BootUI unmeasured-time sentence
def test_unbatched_zero_durations_use_bootui_unmeasured_text() -> None:
    run = Run()
    for _ in range(2):
        events = [sql("insert into orders values (?)") for _ in range(10)]
        for event in events:
            event["durationNanos"] = 0
        run.request(*events)
    finding = next(row for row in run.report()["observations"] if row["kind"] == KIND)
    assert "Total time is unmeasured: every execution was recorded as 0." in finding["limitations"]


# ported: UnbatchedWriteLoopTests.commentedWritesAndReplaceShareTheWriteClassifierButCommentedReadsDoNot
@pytest.mark.parametrize(
    "statement",
    [
        "/* Hibernate */ insert into audit (order_id) values (?)",
        "-- Hibernate\nupdate audit set seen = ?",
        "replace into audit (order_id) values (?)",
    ],
    ids=["comment-prefixed-insert", "comment-prefixed-update", "replace"],
)
def test_commented_writes_and_replace_share_the_write_classifier_but_commented_reads_do_not(
    statement: str,
) -> None:
    run = Run()
    for _ in range(2):
        run.request(*(sql(statement, 1) for _ in range(10)))

    findings = [row for row in run.report()["observations"] if row["kind"] == KIND]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["subject"] == ROUTE
    assert "in 2 of 2 requests, up to 10 times in one" in finding["sentence"]
    assert finding["status"] == "OBSERVED"

    reads = Run()
    for _ in range(2):
        reads.request(*(sql("select replace(x, 'a', 'b') from orders", 1) for _ in range(10)))
        reads.request(*(sql("/* insert into a */ select 1", 1) for _ in range(10)))
        reads.request(*(sql("-- update audit set seen = ?\nselect * from audit", 1) for _ in range(10)))
    assert not any(row["kind"] == KIND for row in reads.report()["observations"])


# ported: UnbatchedWriteLoopTests.aSingleQualifyingRequestIsInsufficient


def test_unbatched_write_loop_is_insufficient_until_two_requests_show_the_loop() -> None:
    run = Run()
    run.request(*(sql("insert into orders (id) values (?)") for _ in range(10)))

    finding = next(row for row in run.report()["observations"] if row["kind"] == KIND)
    assert finding["status"] == "INSUFFICIENT"


# ported: UnbatchedWriteLoopTests.writesInTheirOwnTransactionsOrSplitAcrossTwoAreNotOneLoop
def test_writes_in_their_own_transactions_or_split_across_two_are_not_one_loop() -> None:
    run = Run()
    for _ in range(2):
        own: list[Row] = []
        for j in range(12):
            completed = 1_000 + 100 * j
            own.append(sql(INSERT, completed_nanos=completed))
            own.append(tx(completed - 50, completed + 50))
        run.request(*own, method="POST")
    for _ in range(2):
        split = [sql(INSERT, completed_nanos=(110 if j < 6 else 310) + j) for j in range(12)]
        split.extend([tx(100, 200), tx(300, 400)])
        run.request(*split, method="PUT")

    assert run.observations() == []


# ported: UnbatchedWriteLoopTests.anUnrelatedTransactionNeverChangesWhetherALoopOutsideEveryTransactionIsReported
def test_an_unrelated_transaction_never_changes_whether_a_loop_outside_every_transaction_is_reported() -> None:
    run = Run()
    for _ in range(2):
        events = [sql(INSERT, completed_nanos=500) for _ in range(12)]
        events.append(sql("select * from audit", completed_nanos=110))
        events.append(tx(100, 200))
        run.request(*events)

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "OBSERVED"
    assert any("outside every recorded transaction" in limit for limit in observations[0]["limitations"])


# ported: UnbatchedWriteLoopTests.writesSplitBetweenATransactionAndTheStatementsOutsideItAreNotOneLoop
def test_writes_split_between_a_transaction_and_the_statements_outside_it_are_not_one_loop() -> None:
    run = Run()
    for _ in range(2):
        events: list[Row] = []
        for j in range(6):
            events.append(sql(INSERT, completed_nanos=110 + j))
            events.append(sql(INSERT, completed_nanos=500 + j))
        events.append(tx(100, 200))
        run.request(*events)

    assert run.observations() == []


# ported: UnbatchedWriteLoopTests.aSavepointCommitsWithItsOuterTransactionSoItsWritesStayOneLoop
def test_a_savepoint_commits_with_its_outer_transaction_so_its_writes_stay_one_loop() -> None:
    run = Run()
    for _ in range(2):
        events: list[Row] = []
        for j in range(6):
            events.append(sql(INSERT, completed_nanos=110 + j))
            events.append(sql(INSERT, completed_nanos=160 + j))
        events.append(tx(105, 150, method="Stock.reserve", nested=True, savepoint=True))
        events.append(tx(100, 200))
        run.request(*events)

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "OBSERVED"
    assert "Executions are counted within one transaction." in observations[0]["limitations"]


# ported: UnbatchedWriteLoopTests.aStatementOfAnotherShapeThatCannotBePlacedDoesNotMergeTwoTransactionsOfThisOne
def test_a_statement_of_another_shape_that_cannot_be_placed_does_not_merge_two_transactions_of_this_one() -> None:
    run = Run()
    for _ in range(2):
        events = [sql(INSERT, completed_nanos=(110 if j < 6 else 310) + j) for j in range(12)]
        events.extend(
            [tx(100, 200), tx(300, 400), sql("update audit set seen = true where id = ?", completed_nanos=-1)]
        )
        run.request(*events)

    assert run.observations() == []


# ported: UnbatchedWriteLoopTests.withoutTheTransactionSourceTheLoopIsKeptAndTheMissingGroupingIsSaid
def test_without_the_transaction_source_the_loop_is_kept_and_the_missing_grouping_is_said() -> None:
    run = Run(sources=tuple(s for s in JOURNAL_SOURCES if s != "transaction"))
    for _ in range(2):
        run.request(*(sql(INSERT) for _ in range(12)))

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "OBSERVED"
    assert (
        "Transactions are not recorded, so executions are counted per request, not per transaction."
        in observations[0]["limitations"]
    )


# ported: UnbatchedWriteLoopTests.aStatementThatCannotBePlacedKeepsTheLoopWithoutGroupingIt
def test_a_statement_that_cannot_be_placed_keeps_the_loop_without_grouping_it() -> None:
    run = Run()
    for _ in range(2):
        events = [sql(INSERT, completed_nanos=-1) for _ in range(12)]
        events.append(tx(100, 200))
        run.request(*events)

    observations = run.observations()
    assert len(observations) == 1
    assert any("no monotonic time" in limit for limit in observations[0]["limitations"])


def test_dropped_transaction_events_count_per_request_and_say_so() -> None:
    run = Run()
    for _ in range(2):
        split = [sql(INSERT, completed_nanos=(110 if j < 6 else 310) + j) for j in range(12)]
        split.extend([tx(100, 200), tx(300, 400)])
        run.request(*split)
    run.journal.count_dropped("transaction")

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "PARTIAL"
    assert (
        "Transaction events were dropped, so executions are counted per request, not per transaction."
        in observations[0]["limitations"]
    )


def test_write_on_unwindowed_thread_groups_loop_as_unplaced() -> None:
    run = Run()
    for _ in range(2):
        events = [{**sql(INSERT, completed_nanos=110 + j), "thread": "asyncio-loop"} for j in range(10)]
        events.append(
            {**sql("insert into audit (id) values (?)", completed_nanos=150), "thread": "AnyIO worker thread"}
        )
        events.append(tx(100, 200, thread="asyncio-loop"))
        run.request(*events)

    observations = run.observations()
    assert len(observations) == 1
    limitations = observations[0]["limitations"]
    assert "Executions are counted within one transaction." not in limitations
    assert any("no monotonic time" in limit for limit in limitations)


@pytest.mark.parametrize(
    "statement",
    [
        "/* Hibernate */ insert into audit (order_id) values (1)",
        "-- Hibernate\nupdate audit set seen = 1",
    ],
)
def test_commented_writes_are_recognized_under_full_exposure(statement: str) -> None:
    run = Run(exposure=Exposure.FULL)
    for _ in range(2):
        run.request(*(sql(statement, 1) for _ in range(10)))

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "OBSERVED"


def test_python_advice_unplaced_wording_and_bootui_limitations_order_and_row_shape() -> None:
    run = Run(exposure=Exposure.FULL)
    run.request(
        tx(100, 200),
        tx(130, 140),
        *(sql("insert into audit (order_id) values (101)", completed_nanos=135) for _ in range(12)),
    )
    run.request(
        tx(100, 200),
        tx(130, 140),
        *(sql("insert into audit (order_id) values (101)", completed_nanos=135) for _ in range(10)),
    )

    finding = run.observations()[0]
    assert all("JdbcTemplate" not in check for check in finding["whatToCheck"])
    assert "If writes go through DB-API, send them with `executemany()`." in finding["whatToCheck"]

    limits = finding["limitations"]
    assert limits[0].startswith("Counts executions the database ran with a batch size of one:")
    assert "no monotonic time" in limits[1]
    assert "overlapping" in limits[1]
    assert "thread" in limits[1]
    assert limits[2].startswith("Total time is")
    assert limits[3].startswith("CTE-headed writes")

    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["rows"][0]["cells"][1] == "insert into audit (order_id) values (?)"
    assert detail["rows"][1]["cells"][1] == "insert into audit (order_id) values (?)"


@pytest.mark.xfail(strict=True, reason="fix2")
def test_unbatched_write_loop_detail_columns_match_row_cells_and_bootui() -> None:
    run = Run(exposure=Exposure.FULL)
    for _ in range(2):
        run.request(*(sql("insert into audit (order_id) values (1)") for _ in range(10)))
    finding = run.observations()[0]
    detail = InsightsService(run.journal).insight(str(finding["id"]))
    assert detail["columns"] == ["Request", "Statement", "Executions", "Time (ms)", "Call site"]
    assert all(len(row["cells"]) == len(detail["columns"]) for row in detail["rows"])
