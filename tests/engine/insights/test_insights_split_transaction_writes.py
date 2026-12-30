"""Tests for ``split-transaction-writes`` (BootUI ``SplitTransactionWrites.java`` and
``TransactionPlacementObservationsTests``).
"""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.transaction_journal import event_packet as build_tx_event
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Evaluation
from sharpit.engine.collectors.insights.kinds import split_transaction_writes
from sharpit.engine.collectors.insights.service import InsightsService, id_of
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.engine.masking import Exposure, Masker

KIND = "split-transaction-writes"
Row = dict[str, object]


def sql(
    statement: str,
    completed_nanos: int = 150,
    data_source: str | None = None,
    provenance: str = "EXECUTION",
    thread: str = "http-1",
) -> Row:
    return {
        "source": "sql",
        "sql": statement,
        "traceId": None,
        "thread": thread,
        "durationNanos": 1,
        "startedAt": 1,
        "dataSource": data_source,
        "failed": False,
        "phase": None,
        "completedNanos": completed_nanos,
        "codePathStamp": 0,
        "provenance": provenance,
        "batchSize": 1,
        "callSite": "app.py:1",
    }


def write(data_source: str | None, completed_nanos: int) -> Row:
    return sql("insert into audit values (?)", completed_nanos=completed_nanos, data_source=data_source)


def tx(
    method: str,
    *,
    nested: bool = False,
    savepoint: bool = False,
    rolled_back: bool = False,
    start: int = 100,
    end: int | None = 200,
    begun: bool = True,
    boundary_known: bool = True,
    thread: str = "http-1",
) -> Row:
    event, _, _ = build_tx_event(
        epoch_millis=1_000,
        duration_nanos=-1 if start < 0 or end is None else end - start,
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
        begun=begun,
        boundary_known=boundary_known,
    )
    return dict(event)


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(masker=Masker(exposure, True))
        self.requests = 0

    def request(self, method: str, template: str, *children: Row) -> None:
        self.requests += 1
        request_id = f"r{self.requests}"
        info = RequestInfo(request_id, "ctx", method, template.replace("{id}", "42"), template, 0, 30_000_000)
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        self.journal.offer(http_event(info, [], 1_000_000, 200, template))

    def service(self) -> InsightsService:
        return InsightsService(self.journal)

    def report(self) -> dict[str, Any]:
        return self.service().report()

    def observations(self) -> list[dict[str, Any]]:
        return [row for row in self.report()["observations"] if row["kind"] == KIND]

    def check(self) -> dict[str, Any]:
        return next(row for row in self.report()["checks"] if row["kind"] == KIND)

    def evaluate(self) -> Evaluation:
        return split_transaction_writes.evaluate(project(self.journal))


# ported: TransactionPlacementObservationsTests.writesAcrossIndependentBoundaryCandidatesAreReportedAndJoinedOrRolledBackOnesAreNot  # noqa: E501
def test_writes_across_independent_boundary_candidates_are_reported_and_joined_or_rolled_back_ones_are_not() -> None:
    run = Run()
    # A transaction, then an autocommit write after it.
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql("insert into orders values (1)", 150, data_source="db"),
        sql("insert into audit values (1)", 250, data_source="db"),
    )
    # A REQUIRES_NEW transaction nested inside the outer one.
    run.request(
        "POST",
        "/api/orders",
        tx("AuditService.log", nested=True, start=130, end=140),
        tx("OrderService.place", start=100, end=200),
        sql("insert into orders values (2)", 120, data_source="db"),
        sql("insert into audit values (2)", 135, data_source="db"),
        sql("insert into lines values (2)", 150, data_source="db"),
    )
    # Counterexample: a NESTED savepoint commits with the outer transaction.
    run.request(
        "POST",
        "/api/orders",
        tx("StockService.reserve", nested=True, savepoint=True, start=130, end=140),
        tx("OrderService.place", start=100, end=200),
        sql("update stock set n = 1", 135, data_source="db"),
        sql("insert into orders values (3)", 150, data_source="db"),
    )
    # Counterexample: the transaction rolled back, so only the autocommit write committed.
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", rolled_back=True, start=100, end=200),
        sql("insert into orders values (4)", 150, data_source="db"),
        sql("insert into audit values (4)", 250, data_source="db"),
    )
    run.request("GET", "/api/orders", sql("select * from orders", 150, data_source="db"))

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["sentence"] == (
        "`POST /api/orders` recorded writes in 2 groups across data sources or recorded transaction boundaries "
        "in 2 of 4 requests that wrote; their required atomicity needs verification."
    )
    assert observation["exemplarRequestIds"] == ["r1", "r2"]

    detail = run.service().insight(id_of(KIND, "POST /api/orders"))
    boundaries_cell = detail["rows"][1]["cells"][2]
    assert "`db`, recorded physical boundary" in boundaries_cell
    assert ": 2 writes, first `insert into orders values (?)`" in boundaries_cell
    assert ": 1 write, first `insert into audit values (?)`" in boundaries_cell
    assert "OrderService.place" not in boundaries_cell
    assert "AuditService.log" not in boundaries_cell
    assert "committed" not in boundaries_cell


# ported: TransactionPlacementObservationsTests.writesToTwoNamedSourcesInsideOneWindowAskAboutAtomicityWithoutInventingResourceOwnership  # noqa: E501
@pytest.mark.parametrize("boundary_known", [True, False])
def test_writes_to_two_named_sources_inside_one_window_ask_about_atomicity_without_inventing_resource_ownership(
    boundary_known: bool,
) -> None:
    run = Run()
    run.request(
        "POST",
        "/api/resources",
        tx("OrderService.place", start=100, end=200, boundary_known=boundary_known),
        write("ordersDataSource", 140),
        write("auditDataSource", 150),
    )

    assert run.check()["title"] == "Write atomicity to verify"
    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert "data sources" in observation["sentence"]
    assert "atomicity" in observation["sentence"]
    assert "2 independent units" not in observation["sentence"]
    assert "committed its writes" not in observation["sentence"]
    assert "one may persist" not in observation["sentence"]
    assert observation["eligible"] == 1
    assert observation["affected"] == 1
    detail = run.service().insight(str(observation["id"]))
    assert len(detail["rows"]) == 1
    joined_cells = " ".join(detail["rows"][0]["cells"])
    assert "ordersDataSource" in joined_cells
    assert "auditDataSource" in joined_cells
    assert "autocommit" not in joined_cells
    assert "OrderService.place" not in joined_cells
    assert any("two-phase commit" in limit and "ownership" in limit for limit in observation["limitations"])


# ported: TransactionPlacementObservationsTests.oneKnownSourceOrAnUnknownSourceDoesNotInventAMultiResourceBoundary
def test_one_known_source_or_an_unknown_source_does_not_invent_a_multi_resource_boundary() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/one-resource",
        tx("OrderService.place", start=100, end=200),
        write("ordersDataSource", 140),
        write("ordersDataSource", 150),
    )
    run.request(
        "POST",
        "/api/unknown-resource",
        tx("OrderService.place", start=100, end=200),
        write("ordersDataSource", 140),
        write(None, 150),
    )

    assert run.observations() == []
    assert run.check()["eligibleRequests"] == 2


# ported: TransactionPlacementObservationsTests.rolledBackOrSavepointWindowsDoNotProveTheOwnershipOfTwoNamedSources
@pytest.mark.parametrize("rolled_back", [True, False])
def test_rolled_back_or_savepoint_windows_do_not_prove_the_ownership_of_two_named_sources(
    rolled_back: bool,
) -> None:
    run = Run()
    run.request(
        "POST",
        "/api/resources",
        tx("OrderService.place", rolled_back=rolled_back, start=100, end=200),
        tx("StockService.reserve", nested=True, savepoint=True, start=130, end=170),
        write("ordersDataSource", 140),
        write("auditDataSource", 150),
    )

    observations = run.observations()
    assert len(observations) == 1
    sentence = observations[0]["sentence"]
    assert "atomicity" in sentence
    assert "2 independent units" not in sentence
    assert "committed its writes" not in sentence
    assert "one may persist" not in sentence


# ported: TransactionPlacementObservationsTests.namedResourceFactsDoNotRequireInventedTransactionPlacement
@pytest.mark.parametrize("missing", ["no-window", "unknown-window-time", "unknown-statement-time"])
def test_named_resource_facts_do_not_require_invented_transaction_placement(missing: str) -> None:
    run = Run()
    children: list[Row] = []
    if missing != "no-window":
        children.append(tx("OrderService.place", start=-1 if missing == "unknown-window-time" else 100, end=200))
    children.append(write("ordersDataSource", 140))
    children.append(write("auditDataSource", -1 if missing == "unknown-statement-time" else 150))
    run.request("POST", "/api/resources", *children)

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["eligible"] == 1
    assert observation["affected"] == 1
    assert "atomicity" in observation["sentence"]
    assert any("not proven database or session ownership" in limit for limit in observation["limitations"])


# ported: TransactionPlacementObservationsTests.anUnprovenBoundaryIsNotAutocommitOrAnEligibleAbsenceOfSplitWrites
def test_an_unproven_boundary_is_not_autocommit_or_an_eligible_absence_of_split_writes() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/unknown-boundary",
        tx("OrderService.place", start=100, end=200, boundary_known=False),
        write("ordersDataSource", 140),
        write("ordersDataSource", 150),
    )

    assert run.observations() == []
    check = run.check()
    assert check["eligibleRequests"] == 0
    assert "boundary ownership" in str(check["reason"])


# ported: TransactionPlacementObservationsTests.mixedSourcesAndKnownSplitBoundariesKeepOneRouteIdentityAndRetainedFacts
def test_mixed_sources_and_known_split_boundaries_keep_one_route_identity_and_retained_facts() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/resources",
        tx("OrderService.place", start=100, end=200),
        write("ordersDataSource", 140),
        write("auditDataSource", 150),
    )
    run.request(
        "POST",
        "/api/resources",
        tx("OrderService.place", start=100, end=200),
        write("ordersDataSource", 140),
        write("ordersDataSource", 250),
    )
    run.request(
        "POST",
        "/api/resources",
        tx("OrderService.place", start=100, end=200),
        write("ordersDataSource", 140),
        write("ordersDataSource", 150),
    )
    run.request("POST", "/api/resources", write("ordersDataSource", -1))

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["id"] == id_of(KIND, "POST /api/resources")
    assert observation["eligible"] == 3
    assert observation["affected"] == 2
    assert observation["exemplarRequestIds"] == ["r1", "r2"]
    assert (
        "1 request could not be judged from transaction timing or boundary ownership and is not counted."
        in (observation["limitations"])
    )
    assert (
        "1 request had writes whose transaction timing or boundary ownership could not be established "
        "and are not counted. Captured multi-data-source and known split-boundary facts remain included."
    ) in str(run.check()["reason"])
    assert len(run.service().insight(str(observation["id"]))["rows"]) == 2


# ported: TransactionPlacementObservationsTests.commentedWritesAndReplaceKeepTheirTransactionUnitsWhileCommentedReadsDoNotWrite  # noqa: E501
@pytest.mark.parametrize(
    "statement",
    [
        "/* Hibernate insert */ insert into orders values (?)",
        "-- Hibernate update\nupdate orders set shipped = ?",
        "/* Hibernate delete */ delete from orders where id = ?",
        "/* Hibernate merge */ merge into orders using incoming on orders.id = incoming.id when matched then "
        "update set shipped = ?",
        "replace into orders values (?)",
        "/* Hibernate replace */ replace into orders values (?)",
    ],
)
def test_commented_writes_and_replace_keep_their_transaction_units_while_commented_reads_do_not_write(
    statement: str,
) -> None:
    run = Run()
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql(statement, 150),
        sql("insert into audit values (?)", 250),
        sql("/* delete from orders */ select * from orders", 260),
        sql("-- update orders set shipped = ?\nselect * from orders", 270),
    )
    run.request(
        "GET",
        "/api/read-only",
        sql("/* insert into orders values (?) */ select * from orders", 150),
        sql("select 'delete from orders' from orders", 250),
    )

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["subject"] == "POST /api/orders"
    assert "recorded writes in 2 groups" in observation["sentence"]
    assert "in 1 of 1 request" in observation["sentence"]
    assert "atomicity" in observation["sentence"]
    assert observation["exemplarRequestIds"] == ["r1"]
    rows = run.service().insight(str(observation["id"]))["rows"]
    assert len(rows) == 1
    assert rows[0]["cells"][:2] == ["r1", "2"]
    assert "recorded physical boundary" in rows[0]["cells"][2]
    assert "autocommit candidate" in rows[0]["cells"][2]
    assert "OrderService.place" not in rows[0]["cells"][2]


def test_dropped_transaction_events_keep_retained_split_findings_with_partial_status() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql("insert into orders values (?)", 150),
        sql("insert into audit values (?)", 250),
    )
    run.journal.count_dropped("transaction")

    check = run.check()
    assert check["status"] == "PARTIAL"
    assert check["eligibleRequests"] == 1
    assert check["findings"] == 1
    assert "dropped 1 events" in str(check["reason"])
    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["status"] == "PARTIAL"


def test_eviction_stub_marks_only_that_request_incomplete_while_retained_splits_stay_partial() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/hold",
        tx("OrderService.hold", start=100, end=None, boundary_known=False),
        sql("insert into orders values (?)", 120),
        sql("insert into audit values (?)", 140),
    )
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=300, end=400),
        sql("insert into orders values (?)", 350),
        sql("insert into audit values (?)", 450),
    )
    run.journal.count_dropped("transaction")

    check = run.check()
    assert check["status"] == "PARTIAL"
    assert check["eligibleRequests"] == 1
    assert check["findings"] == 1
    assert "1 request had writes whose transaction timing" in str(check["reason"])
    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["subject"] == "POST /api/orders"
    assert observations[0]["status"] == "PARTIAL"


def test_the_autocommit_candidate_limitation_is_shown() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql("insert into orders values (?)", 150),
        sql("insert into audit values (?)", 250),
    )

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert (
        "A write outside recorded transactions is an autocommit candidate, not proof; manual DBAPI "
        "transactions and uncaptured boundaries are not recognized. A recorded commit or rollback does "
        "not establish the outcome of every resource's writes."
    ) in observation["limitations"]
    detail = run.service().insight(str(observation["id"]))
    assert "outside recorded transactions (autocommit candidate)" in detail["rows"][0]["cells"][2]


def test_a_savepoint_with_no_recorded_root_leaves_the_request_unplaced() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/orders",
        tx("StockService.reserve", nested=False, savepoint=True, start=100, end=200),
        sql("update stock set n = 1", 150),
        sql("insert into audit values (?)", 250),
    )

    assert run.observations() == []
    check = run.check()
    assert check["eligibleRequests"] == 0
    assert "boundary ownership" in str(check["reason"])


def test_async_overlap_adds_the_thread_placement_limitation() -> None:
    run = Run()
    # Sequential independent windows on the same loop thread stay placed.
    run.request(
        "POST",
        "/api/async",
        tx("OrderService.place", start=100, end=140, thread="asyncio-loop"),
        tx("AuditService.log", start=160, end=200, thread="asyncio-loop"),
        sql("insert into orders values (?)", 120, thread="asyncio-loop"),
        sql("insert into audit values (?)", 180, thread="asyncio-loop"),
    )
    # Partially overlapping independent windows on the same loop thread cannot be placed.
    run.request(
        "POST",
        "/api/async",
        tx("OrderService.place", start=100, end=200, thread="asyncio-loop"),
        tx("AuditService.log", start=150, end=250, thread="asyncio-loop"),
        sql("insert into orders values (?)", 175, thread="asyncio-loop"),
    )

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["eligible"] == 1
    assert observation["affected"] == 1
    assert any("matched by monotonic time and thread name" in limit for limit in observation["limitations"])
    assert (
        "1 request could not be judged from transaction timing or boundary ownership and is not counted."
        in observation["limitations"]
    )
    assert "1 request had writes whose transaction timing or boundary ownership" in str(run.check()["reason"])


def test_the_title_is_write_atomicity_to_verify() -> None:
    run = Run()
    assert run.check()["title"] == "Write atomicity to verify"
    assert listing.of(KIND).outcome is listing.Outcome.NOT_VALIDATED


def test_metadata_only_withholds_request_ids() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.request("POST", "/api/orders", sql("insert into orders values (?)", 150))

    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])


def test_contained_unnested_same_thread_windows_are_unplaced_with_no_split_finding() -> None:
    run = Run()
    run.request(
        "POST",
        "/api/async",
        tx("AsyncA.run", start=100, end=200, thread="asyncio-loop"),
        tx("AsyncB.run", start=130, end=140, thread="asyncio-loop"),
        sql("insert into orders values (?)", 120, thread="asyncio-loop"),
        sql("insert into audit values (?)", 135, thread="asyncio-loop"),
    )

    assert run.observations() == []
    check = run.check()
    assert check["eligibleRequests"] == 0
    assert check["findings"] == 0
    assert "boundary ownership" in str(check["reason"])


@pytest.mark.parametrize(
    "statement",
    [
        "/* Hibernate insert */ insert into orders values (1)",
        "-- Hibernate update\nupdate orders set shipped = 1",
    ],
)
def test_commented_writes_are_recognized_under_full_exposure(statement: str) -> None:
    run = Run(Exposure.FULL)
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql(statement, 150),
        sql("insert into audit values (2)", 250),
        sql("/* delete from orders */ select * from orders", 260),
    )
    run.request(
        "GET",
        "/api/read-only",
        sql("/* insert into orders values (1) */ select * from orders", 150),
    )

    observations = run.observations()
    assert len(observations) == 1
    assert observations[0]["subject"] == "POST /api/orders"
    rows = run.service().insight(str(observations[0]["id"]))["rows"]
    assert rows[0]["cells"][:2] == ["r1", "2"]


def test_split_rows_use_display_shape_under_full_exposure() -> None:
    run = Run(Exposure.FULL)
    run.request(
        "POST",
        "/api/orders",
        tx("OrderService.place", start=100, end=200),
        sql("/* Hibernate insert */ insert into orders values (42)", 150),
        sql("insert into audit values ('secret-token-value')", 250),
    )

    observation = run.observations()[0]
    boundaries = str(run.service().insight(str(observation["id"]))["rows"][0]["cells"][2])
    assert "insert into orders values (?)" in boundaries
    assert "insert into audit values (?)" in boundaries
    assert "42" not in boundaries
    assert "secret-token-value" not in boundaries


# ported: TransactionPlacementObservationsTests.detachedReadThenWriteAcrossTransactionsOnKafkaListenerIsReported
def test_detached_read_then_write_across_transactions_is_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            "/api/customers/balance",
            tx("SimpleJpaRepository.findById", start=100, end=140),
            sql("select id, balance from customer where id = ?", 120, data_source="db"),
            tx("SimpleJpaRepository.save", start=160, end=220),
            sql("select id, balance from customer where id = ?", 175, data_source="db"),
            sql("update customer set balance = ? where id = ?", 200, data_source="db"),
        )

    observations = run.observations()
    assert len(observations) == 1
    observation = observations[0]
    assert observation["subject"] == "POST /api/customers/balance"
    assert observation["status"] == "OBSERVED"
    assert "read `customer` in one transaction and updated it in a second transaction" in observation["sentence"]
    assert "3 of 3 requests that wrote" in observation["sentence"]
    assert "version_id_col" in observation["whatToCheck"][0]
    (finding,) = run.evaluate().findings
    assert finding.listed is True
    assert finding.unlisted is None
    detail = run.service().insight(str(observation["id"]))
    assert (
        "boundary 1 read `select id, balance from customer where id = ?`; "
        "boundary 2 re-selected and wrote `update customer set balance = ? where id = ?`"
    ) in detail["rows"][0]["cells"][2]


def test_detached_read_then_write_below_threshold_is_unlisted_with_on_request_reason() -> None:
    run = Run()
    for _ in range(2):
        run.request(
            "POST",
            "/api/customers/balance",
            tx("Repo.find", start=100, end=140),
            sql("select id, balance from customer where id = ?", 120, data_source="db"),
            tx("Repo.save", start=160, end=220),
            sql("update customer set balance = ? where id = ?", 200, data_source="db"),
        )

    (finding,) = run.evaluate().findings
    assert finding.sufficient is False
    assert finding.listed is False
    assert finding.unlisted == listing.ON_REQUEST
    assert "(3 requests needed to establish a pattern)." in finding.sentence


# ported: TransactionPlacementObservationsTests.selectPrefixInAFunctionNameDoesNotProveADetachedRead
def test_select_prefix_in_a_function_name_does_not_prove_a_detached_read() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            "/archive",
            tx("Repo.find", start=100, end=140),
            sql("select_into_archive (select id from orders)", 120, data_source="db"),
            tx("Repo.save", start=160, end=220),
            sql("update orders set archived = ? where id = ?", 200, data_source="db"),
        )
    assert run.observations() == []


# ported: TransactionPlacementObservationsTests.updateSubqueryReferencingEarlierReadTableDoesNotFalselyClaimThatTableWasUpdated  # noqa: E501
def test_update_subquery_referencing_earlier_read_table_does_not_falsely_claim_that_table_was_updated() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            "/adjust",
            tx("OrderRepo.find", start=100, end=140),
            sql("select id from orders where id = ?", 120, data_source="db"),
            tx("AccountRepo.adjust", start=160, end=220),
            sql(
                "update accounts set balance = 0 where order_id in (select id from orders where id = ?)",
                200,
                data_source="db",
            ),
        )
    assert run.observations() == []


def test_detached_read_then_write_skips_requests_with_ai_calls() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            "/api/ai-step",
            tx("Repo.find", start=100, end=140),
            sql("select id from customer where id = ?", 120, data_source="db"),
            {"source": "ai", "operation": "chat", "model": "gpt-4o"},
            tx("Repo.save", start=160, end=220),
            sql("update customer set balance = ? where id = ?", 200, data_source="db"),
        )
    assert run.observations() == []


def test_detached_read_then_write_skips_two_named_data_sources() -> None:
    """BootUI's guard for a producer that names the source. sharpit's SQL events carry none: the live two-database
    case is in ``test_insights_read_then_write_live.py``."""
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            "/api/two-dbs",
            tx("Repo.find", start=100, end=140),
            sql("select id from customer where id = ?", 120, data_source="replica"),
            tx("Repo.save", start=160, end=220),
            sql("update customer set balance = ? where id = ?", 200, data_source="primary"),
        )
    assert run.observations() == []


def test_single_transaction_requests_do_not_parse_shapes_or_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine.collectors.insights import text as insights_text

    calls = {"shape": 0, "tables": 0, "target": 0}
    real_shape = split_transaction_writes.display_shape
    real_tables = split_transaction_writes.sql_tables
    real_target = split_transaction_writes.write_target

    def count_shape(stmt: str) -> str:
        calls["shape"] += 1
        return real_shape(stmt)

    def count_tables(stmt: str | None) -> list[str]:
        calls["tables"] += 1
        return real_tables(stmt)

    def count_target(stmt: str | None) -> str | None:
        calls["target"] += 1
        return real_target(stmt)

    monkeypatch.setattr(split_transaction_writes, "display_shape", count_shape)
    monkeypatch.setattr(insights_text, "display_shape", count_shape)
    monkeypatch.setattr(split_transaction_writes, "sql_tables", count_tables)
    monkeypatch.setattr(split_transaction_writes, "write_target", count_target)

    run = Run()
    for _ in range(25):
        run.request(
            "POST",
            "/api/single",
            tx("Repo.save", start=100, end=200),
            *(sql("select id, name from items where id = ?", 110 + i, data_source="db") for i in range(5)),
            sql("update items set name = ? where id = ?", 180, data_source="db"),
        )
    evaluation = run.evaluate()
    assert evaluation.eligible == 25
    assert evaluation.findings == []
    assert calls == {"shape": 0, "tables": 0, "target": 0}


def test_equal_statements_are_parsed_once_per_report_in_detached_and_split_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sharpit.engine.collectors.insights import text as insights_text

    calls = {"shape": 0, "tables": 0, "target": 0}
    real_shape = split_transaction_writes.display_shape
    real_tables = split_transaction_writes.sql_tables
    real_target = split_transaction_writes.write_target

    def count_shape(stmt: str) -> str:
        calls["shape"] += 1
        return real_shape(stmt)

    def count_tables(stmt: str | None) -> list[str]:
        calls["tables"] += 1
        return real_tables(stmt)

    def count_target(stmt: str | None) -> str | None:
        calls["target"] += 1
        return real_target(stmt)

    monkeypatch.setattr(split_transaction_writes, "display_shape", count_shape)
    monkeypatch.setattr(insights_text, "display_shape", count_shape)
    monkeypatch.setattr(split_transaction_writes, "sql_tables", count_tables)
    monkeypatch.setattr(split_transaction_writes, "write_target", count_target)

    run = Run()
    for _ in range(20):
        # 2-tx non-matching: 5 equal reads on orders, 1 update on accounts
        run.request(
            "POST",
            "/api/miss",
            tx("Repo.find", start=100, end=140),
            *(sql("select id from orders where id = ?", 110 + i, data_source="db") for i in range(5)),
            tx("Repo.save", start=160, end=220),
            sql("update accounts set balance = ? where id = ?", 200, data_source="db"),
        )
    evaluation = run.evaluate()
    assert evaluation.eligible == 20
    assert evaluation.findings == []
    assert calls["shape"] == 0
    assert calls["tables"] == 1
    assert calls["target"] == 1

    calls["shape"] = calls["tables"] = calls["target"] = 0
    match_run = Run()
    for _ in range(20):
        # 2-tx matching read-then-write on customer (same 2 statements 20 times)
        match_run.request(
            "POST",
            "/api/hit",
            tx("Repo.find", start=100, end=140),
            sql("select id, balance from customer where id = ?", 120, data_source="db"),
            tx("Repo.save", start=160, end=220),
            sql("select id, balance from customer where id = ?", 175, data_source="db"),
            sql("update customer set balance = ? where id = ?", 200, data_source="db"),
        )
    match_eval = match_run.evaluate()
    assert len(match_eval.findings) == 1
    assert calls["shape"] == 2
    assert calls["tables"] == 1
    assert calls["target"] == 1


def test_stale_open_transaction_matching_a_committed_one_is_deduplicated() -> None:
    run = Run()
    committed = tx("OrderService.place", start=100, end=200)
    run.request("POST", "/api/orders", committed, sql("update orders set total = ?", 150, data_source="db"))
    stale_open = {**committed, "requestId": "r1", "durationNanos": -1, "boundaryKnown": False}
    service = InsightsService(run.journal, open_transactions=lambda: (stale_open,))
    report = service.report()
    stw = next(c for c in report["checks"] if c["kind"] == KIND)
    assert stw["eligibleRequests"] == 1
    assert stw["reason"] is None
    war = next(c for c in report["checks"] if c["kind"] == "work-after-response")
    assert "has not ended or has no monotonic time" not in str(war["reason"] or "")
