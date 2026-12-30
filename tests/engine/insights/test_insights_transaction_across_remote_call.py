"""``transaction-across-remote-call`` over synthetic journals (BootUI ``TransactionAcrossRemoteCallTests``).

The production path is tests/fastapi/test_transaction_across_remote_call.py.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import pytest

from sharpit.engine.capture import outbound
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.kinds import transaction_across_remote_call as kind
from sharpit.engine.collectors.insights.service import InsightsService, PoolLookups
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sqlcapture import SqlCapture
from sharpit.engine.masking import Exposure, Masker

KIND = "transaction-across-remote-call"
MS = 1_000_000
PLACE, UPDATE, SUBMIT, GENERATE = "app.orders:place:40", "app.stock:update:9", "app.pay:submit:12", "app.ai:run:7"
Row = dict[str, Any]


def transaction(method: str, start_ms: int, end_ms: int, **fields: object) -> Row:
    return {
        "source": "transaction", "method": method, "startNanos": start_ms * MS,
        "durationNanos": (end_ms - start_ms) * MS, "begun": True, "boundaryKnown": True, "savepoint": False,
        "nested": False, "rolledBack": False, "readOnly": False, "thread": "MainThread", **fields,
    }  # fmt: skip


def connection(held_ms: int, *, at_ms: int = 0, wait_ms: int | None = None, name: str | None = "db") -> Row:
    return {
        "source": "connection", "dataSource": name, "checkoutNanos": at_ms * MS, "durationNanos": held_ms * MS,
        "waitNanos": None if wait_ms is None else wait_ms * MS, "statements": 1,
    }  # fmt: skip


def sql(effect: str, completed_ms: int | None = 10, **fields: object) -> Row:
    return {
        "source": "sql", "sql": "select * from orders", "provenance": "EXECUTION", "failed": False,
        "sqlEffect": effect, "completedNanos": None if completed_ms is None else completed_ms * MS,
        "durationNanos": 2 * MS, "thread": "MainThread", **fields,
    }  # fmt: skip


def call(path: str, completed_ms: int | None, duration_ms: int | None, **fields: object) -> Row:
    return {
        "source": "rest-client", "method": "GET", "scheme": "http", "host": "stock:8080", "path": path, "status": 200,
        "clientType": "httpx.AsyncClient", "failed": False,
        "completedNanos": None if completed_ms is None else completed_ms * MS,
        "durationNanos": None if duration_ms is None else duration_ms * MS, **fields,
    }  # fmt: skip


def ai(completed_ms: int | None, duration_ms: int | None, **fields: object) -> Row:
    return {
        "source": "ai", "operation": "chat", "provider": "openai", "model": "gpt-4o", "failed": False,
        "completedNanos": None if completed_ms is None else completed_ms * MS,
        "durationNanos": None if duration_ms is None else duration_ms * MS, **fields,
    }  # fmt: skip


def _ten(name: str) -> int | None:
    return 10 if name == "db" else None


class Run:
    def __init__(
        self,
        sources: Iterable[str] | None = None,
        *,
        pool: bool = False,
        hidden: str | None = None,
        exposure: Exposure = Exposure.MASKED,
    ) -> None:
        self.journal = RuntimeJournal(
            sources=None if sources is None else tuple(sources), masker=Masker(exposure, True)
        )
        self.service = InsightsService(
            self.journal,
            panel_enabled=lambda panel: panel != hidden,
            pool_lookups=PoolLookups(size=_ten if pool else None),
        )
        self._requests = 0

    def request(self, route: str, *events: Row) -> str:
        self._requests += 1
        request_id = f"r{self._requests}"
        for event in events:
            self.journal.offer({"epochMillis": 1, **event, "requestId": request_id})
        method, _, path = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, path, None, 0, 200 * MS)
        self.journal.offer(http_event(info, [], MS, 200, path))
        return request_id

    def observations(self) -> list[Row]:
        report: Any = self.service.report()
        return [o for o in report["observations"] if o["kind"] == KIND]

    def only(self) -> Row:
        found = self.observations()
        assert len(found) == 1
        return found[0]

    def check(self) -> Row:
        report: Any = self.service.report()
        return next(c for c in report["checks"] if c["kind"] == KIND)

    def detail(self) -> Row:
        return self.service.insight(str(self.only()["id"]))

    def cells(self) -> list[list[str]]:
        return [row["cells"] for row in self.detail()["rows"]]


# ported: TransactionAcrossRemoteCallTests.aTransactionOpenAcrossACallIsReportedWithItsHeldConnectionAndALabelledEstimate  # noqa: E501
def test_a_transaction_open_across_a_call_is_reported_with_its_connection_and_a_labelled_estimate() -> None:
    run = Run(pool=True)
    for _ in range(4):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), connection(99), call("/items", 80, 50))
    # Counterexample: the call starts after the transaction committed.
    run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 170, 50))
    # Insufficient: two transactions only.
    for _ in range(2):
        run.request("PUT /api/stock", transaction(UPDATE, 0, 100), call("/sync", 80, 50))

    found = run.observations()
    assert [row["status"] for row in found] == ["OBSERVED", "INSUFFICIENT"]
    assert found[0]["sentence"] == (
        "`POST /api/orders`: `app.orders:place:40` kept its transaction open across a call to `GET stock:8080/items` "
        "in 4 of 5 requests that both called out and opened a transaction; its calls took a median 50 ms, and its "
        "connection was held a median 99 ms. Capacity note: at mean 99 ms connection-time per request, about 101 "
        "requests/s on this route would saturate all 10 connections of `db` (assuming steady arrivals and no other "
        "routes sharing the pool)."
    )
    # no statement was recorded, so the absence of a write is not proven
    assert "before the transaction begins or after it commits" in found[0]["whatToCheck"][0]
    assert found[1]["subject"] == "PUT /api/stock"
    assert found[1]["sentence"].endswith(" Reported from 3 transactions.")
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert check["eligibleRequests"] == 7


# ported: TransactionAcrossRemoteCallTests.concurrentCheckoutsWaitTimeAndSqlWritesAdjustTheCapacityNoteAndGuidance
def test_concurrent_checkouts_wait_time_and_writes_adjust_the_capacity_note_and_the_guidance() -> None:
    run = Run(pool=True)
    for held in (200, 100, 100):
        run.request(
            "POST /api/checkout",
            transaction(SUBMIT, 0, 220),
            sql("write"),
            connection(held, wait_ms=12),
            connection(60, at_ms=20, wait_ms=0),
            call("/charge", 90, 50),
        )

    found = run.only()
    assert "median 100 ms (max 200 ms), waiting up to 12 ms for a checkout." in found["sentence"]
    assert "(up to 2 concurrent checkouts per request)" in found["sentence"]
    assert "about 52 requests/s" in found["sentence"]
    assert "before the write transaction begins" in found["whatToCheck"][0]


# ported: TransactionAcrossRemoteCallTests.enoughTransactionsWhoseCallsAreFastAreNotReportedAsNeedingMoreTraffic
def test_enough_transactions_whose_calls_are_fast_are_not_reported_as_needing_more_traffic() -> None:
    run = Run()
    for _ in range(4):
        run.request("PUT /api/stock", transaction(UPDATE, 0, 100), call("/sync", 80, 5))
    assert run.observations() == []
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert (
        "1 transactional method kept a transaction open only across calls under 20 ms, so it is not reported."
        in check["reason"]
    )


# ported: TransactionAcrossRemoteCallTests.fewTransactionsWhoseCallsAreFastAreNotReportedAsNeedingMoreTraffic
def test_few_transactions_whose_calls_are_fast_are_not_reported_as_needing_more_traffic() -> None:
    run = Run()
    for _ in range(2):
        run.request("PUT /api/stock", transaction(UPDATE, 0, 100), call("/sync", 80, 1))
        run.request("PUT /api/items", transaction(PLACE, 0, 100), call("/sync", 80, 1))
    assert run.observations() == []
    assert (
        "2 transactional methods kept a transaction open only across calls under 20 ms, so they are not reported."
        in run.check()["reason"]
    )


@pytest.mark.parametrize(("duration_ms", "reported"), [(19, 0), (20, 1)])
def test_a_call_counts_from_20_ms(duration_ms: int, reported: int) -> None:
    run = Run()
    for _ in range(3):
        run.request("PUT /api/stock", transaction(UPDATE, 0, 100), call("/sync", 80, duration_ms))
    assert run.check()["status"] == "EVALUATED"
    assert len(run.observations()) == reported


# ported: TransactionAcrossRemoteCallTests.aSlowCallAmongFastOnesIsReportedEvenThoughTheMedianCallIsFast
def test_a_slow_call_among_fast_ones_is_reported_even_though_the_median_call_is_fast() -> None:
    run = Run()
    for _ in range(4):
        run.request(
            "POST /api/orders",
            transaction(PLACE, 0, 600),
            *(call("/items", 10 + 3 * number, 2) for number in range(9)),
            call("/charge", 550, 500, method="POST", host="payments:8080"),
        )
    found = run.only()
    assert found["status"] == "OBSERVED"
    assert "its calls took a median 2.0 ms, the slowest 500 ms (`POST payments:8080/charge`)." in found["sentence"]
    assert "under 20 ms" not in (run.check()["reason"] or "")


# ported: TransactionAcrossRemoteCallTests.aiOnlyCallsArePlacedAtTheirMonotonicStartEvenWhenTheyFinishAfterTheTransaction  # noqa: E501
def test_ai_calls_are_placed_at_their_start_even_when_they_finish_after_the_transaction() -> None:
    run = Run(("http", "transaction", "ai"))
    generate = transaction(GENERATE, 0, 100)
    for _ in range(3):
        run.request("POST /api/generate", generate, ai(180, 100))
    run.request("POST /api/generate", generate, ai(180, 50))
    run.request("POST /api/generate", generate, ai(160, 60))
    run.request("POST /api/generate", generate, ai(None, 30))
    run.request("POST /api/generate", generate, ai(80, None))

    found = run.only()
    assert found["status"] == "OBSERVED"
    assert found["affected"] == 3
    assert "`AI chat (gpt-4o)` in 3 of 5 requests" in found["sentence"]
    assert found["evidenceRows"] == 3
    assert run.cells()[0] == ["r1", "AI chat (gpt-4o)", "100", "100", "unknown", "unknown"]
    assert run.check()["status"] == "EVALUATED"
    assert "Without the rest-client source" in run.check()["reason"]


# ported: TransactionAcrossRemoteCallTests.aNestedRestClientCallIsNotCountedAgainButAnIndependentRestCallStillIs
def test_a_rest_call_nested_in_an_ai_call_is_not_counted_again_but_an_independent_one_is() -> None:
    run = Run()
    generate = transaction(GENERATE, 0, 150)
    for _ in range(3):
        run.request("POST /api/generate", generate, ai(130, 100), call("/models", 90, 50))
    run.request("POST /api/generate", generate, ai(130, 100), call("/independent", 140, 5))

    found = run.only()
    assert found["status"] == "OBSERVED"
    assert found["affected"] == 4
    assert "its calls took a median 100 ms" in found["sentence"]
    assert found["evidenceRows"] == 5
    calls = [row[1] for row in run.cells()]
    assert calls == ["AI chat (gpt-4o)"] * 4 + ["GET stock:8080/independent"]


@pytest.mark.parametrize(
    ("completed_ms", "duration_ms", "counted"),
    [(130, 100, False), (120, 95, True), (135, 30, True), (140, 120, True)],
    ids=["the same time", "started before the AI call", "ended after the AI call", "around the AI call"],
)
def test_only_an_http_call_that_an_ai_call_contains_whole_is_the_same_wait(
    completed_ms: int, duration_ms: int, counted: bool
) -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/generate",
            transaction(GENERATE, 0, 150), ai(130, 100), call("/models", completed_ms, duration_ms),
        )  # fmt: skip
    calls = [row[1] for row in run.cells()]
    assert ("GET stock:8080/models" in calls) is counted


# ported: TransactionAcrossRemoteCallTests.restCallInsideTransactionStillCountsWhenEnclosingAiCallStartedBeforeIt
def test_a_rest_call_in_a_transaction_still_counts_when_the_ai_call_around_it_started_before() -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/generate", transaction(GENERATE, 50, 150), ai(120, 100), call("/models", 100, 50))
    found = run.only()
    assert "`GET stock:8080/models` in 3 of 3 requests" in found["sentence"]
    assert found["evidenceRows"] == 3


# ported: TransactionAcrossRemoteCallTests.neitherRemoteSourceAvailableMakesTheCheckNotApplicable
def test_without_either_source_of_calls_the_check_is_not_applicable() -> None:
    run = Run(("http", "transaction"))
    run.request("POST /api/generate", transaction(GENERATE, 0, 100))
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == (
        "Neither REST client nor AI calls are recorded and visible, so calls cannot be placed in transactions."
    )


# ported: TransactionAcrossRemoteCallTests.restOnlySourceStillReportsCalls
def test_the_rest_client_source_alone_still_reports_calls() -> None:
    run = Run(("http", "transaction", "rest-client"))
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 80, 50))
    assert run.only()["status"] == "OBSERVED"
    assert run.check()["status"] == "EVALUATED"
    assert "Without the ai source" in run.check()["reason"]


# ported: TransactionAcrossRemoteCallTests.hiddenRemotePanelsCannotSupplyOrSuppressEvidenceFromAVisibleSource
@pytest.mark.parametrize(
    ("run", "shown", "absent"),
    [
        (Run(hidden="ai"), "GET stock:8080/models", "AI chat"),
        (Run(("http", "transaction", "ai")), "AI chat", "stock:8080/models"),
    ],
    ids=["the AI panel is off", "the rest-client source is off"],
)
def test_a_hidden_source_neither_supplies_nor_suppresses_evidence(run: Run, shown: str, absent: str) -> None:
    for _ in range(3):
        run.request("POST /api/generate", transaction(GENERATE, 0, 150), ai(130, 100), call("/models", 90, 50))
    sentence = run.only()["sentence"]
    assert shown in sentence
    assert absent not in sentence


def test_the_outermost_of_nested_transactions_is_named_and_a_savepoint_never_is() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders",
            transaction(UPDATE, 20, 90),
            transaction(PLACE, 10, 100),
            transaction(SUBMIT, 0, 200, savepoint=True),
            call("/items", 80, 50),
        )
    assert "`app.orders:place:40` kept its transaction open" in run.only()["sentence"]


def test_one_line_that_opens_two_transactions_in_a_request_counts_the_request_once() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders",
            transaction(PLACE, 0, 50), call("/items", 40, 30),
            transaction(PLACE, 60, 110), call("/items", 100, 30),
        )  # fmt: skip
    found = run.only()
    assert (found["affected"], found["eligible"]) == (3, 3)
    assert found["evidenceRows"] == 6


@pytest.mark.parametrize(
    ("statement", "advice"),
    [
        (sql("read"), "No SQL write was recorded inside these transactions"),
        (sql("write"), "before the write transaction begins"),
        (sql("write", failed=True), "before the transaction begins or after it commits"),
        (sql("unknown"), "before the transaction begins or after it commits"),
        (sql("write", completed_ms=None), "before the write transaction begins"),
        (sql("read", completed_ms=None), "before the transaction begins or after it commits"),
        (sql("read", provenance="PREPARATION"), "before the transaction begins or after it commits"),
    ],
    ids=["read", "write", "failed write", "unjudged", "untimed write", "untimed read", "only prepared"],
)
def test_the_advice_says_a_transaction_only_read_when_every_statement_is_known_to(statement: Row, advice: str) -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), statement, call("/items", 80, 50))
    assert advice in run.only()["whatToCheck"][0]


def test_a_write_outside_the_transaction_is_not_its_own() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders", transaction(PLACE, 0, 100), sql("read"), sql("write", 150), call("/items", 80, 50)
        )
    assert "No SQL write was recorded inside these transactions" in run.only()["whatToCheck"][0]


def test_without_the_sql_source_no_transaction_is_said_to_only_read() -> None:
    run = Run(("http", "transaction", "rest-client"))
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 80, 50))
    assert "before the transaction begins or after it commits" in run.only()["whatToCheck"][0]


def test_while_some_engines_are_not_traced_no_transaction_is_said_to_only_read() -> None:
    run = Run()
    run.service.sql_capture = lambda: SqlCapture.recorded_except("One engine is not traced.")
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), sql("read"), call("/items", 80, 50))
    assert "before the transaction begins or after it commits" in run.only()["whatToCheck"][0]


def test_what_was_not_measured_is_unknown_and_not_zero() -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), connection(99), call("/items", 80, 50))
        run.request("PUT /api/stock", transaction(UPDATE, 0, 100), call("/sync", 80, 50))
    by_route = {row["subject"]: row for row in run.observations()}
    assert sorted(by_route) == ["POST /api/orders", "PUT /api/stock"]
    held: Any = run.service.insight(str(by_route["POST /api/orders"]["id"]))
    without: Any = run.service.insight(str(by_route["PUT /api/stock"]["id"]))
    assert held["columns"] == [
        "Request", "Call", "Call (ms)", "Transaction open (ms)", "Connection held (ms)", "Checkout wait (ms)",
    ]  # fmt: skip
    assert held["rows"][0]["cells"] == ["r1", "GET stock:8080/items", "50", "100", "99", "unknown"]
    assert without["rows"][0]["cells"] == ["r2", "GET stock:8080/sync", "50", "100", "unknown", "unknown"]
    assert "waiting up to" not in by_route["POST /api/orders"]["sentence"]
    assert "connection was held" not in by_route["PUT /api/stock"]["sentence"]
    assert any(
        "pool size of the data source is unknown" in text for text in by_route["POST /api/orders"]["limitations"]
    )


def test_a_call_without_a_time_is_no_evidence() -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 80, None))
        run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", None, 50))
    assert run.check()["status"] == "INSUFFICIENT"
    assert run.observations() == []
    assert run.check()["eligibleRequests"] == 0


def test_a_model_name_that_is_masked_does_not_hide_the_rest_of_the_sentence() -> None:
    run = Run()
    secret = "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc"
    for _ in range(3):
        run.request("POST /api/generate", transaction(GENERATE, 0, 150), ai(130, 100, model=secret))
    sentence = run.only()["sentence"]
    assert "`AI chat` in 3 of 3 requests" in sentence
    assert sentence.endswith("a median 100 ms.")


def test_metadata_only_exposure_withholds_the_check() -> None:
    run = Run(exposure=Exposure.METADATA_ONLY)
    run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 80, 50))
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "Request ids are withheld at METADATA_ONLY exposure" in check["reason"]


def test_calls_of_one_transaction_that_ran_at_the_same_time_count_once_in_their_time_together() -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 200), call("/items", 60, 50), call("/prices", 90, 60))
    sentence = run.only()["sentence"]
    assert (
        " Together the calls of one transaction took a median 80 ms of it, with calls at the same time counted once."
    ) in sentence
    assert "110 ms" not in sentence


def test_the_time_of_the_calls_together_ends_with_their_transaction() -> None:
    run = Run()
    for _ in range(3):
        run.request("POST /api/orders", transaction(PLACE, 0, 100), call("/items", 40, 30), ai(180, 100))
    assert "Together the calls of one transaction took a median 50 ms of it" in run.only()["sentence"]


def test_a_transaction_with_one_call_gives_no_time_of_its_calls_together() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders",
            transaction(PLACE, 0, 50), call("/items", 40, 30),
            transaction(PLACE, 60, 110), call("/items", 100, 30),
        )  # fmt: skip
    sentence = run.only()["sentence"]
    assert "kept its transaction open" in sentence
    assert "Together" not in sentence


@pytest.mark.parametrize(("sources", "said"), [(None, True), (("http", "transaction", "ai"), False)])
def test_what_the_time_of_an_http_call_covers_is_said_where_such_calls_are_recorded(sources: Any, said: bool) -> None:
    run = Run(sources)
    for _ in range(3):
        run.request("POST /api/generate", transaction(GENERATE, 0, 150), ai(130, 100))
    assert (outbound.LIMITATION in run.only()["limitations"]) is said


class _Steps(int):
    """A time that counts each comparison, sum and difference it takes part in, so growth is measured in work."""

    taken = 0

    def _step(self, result: Any) -> Any:
        _Steps.taken += 1
        return _Steps(result) if type(result) is int else result

    def __lt__(self, other: Any) -> Any:
        return self._step(int.__lt__(self, other))

    def __le__(self, other: Any) -> Any:
        return self._step(int.__le__(self, other))

    def __gt__(self, other: Any) -> Any:
        return self._step(int.__gt__(self, other))

    def __ge__(self, other: Any) -> Any:
        return self._step(int.__ge__(self, other))

    def __eq__(self, other: Any) -> Any:
        return self._step(int.__eq__(self, other))

    __hash__ = int.__hash__

    def __add__(self, other: Any) -> Any:
        return self._step(int.__add__(self, other))

    __radd__ = __add__

    def __sub__(self, other: Any) -> Any:
        return self._step(int.__sub__(self, other))


def _steps_to_judge(events: Iterable[Row]) -> int:
    """The steps of the check over one request with ``events``, whose calls are all placed."""
    records: dict[str, list[Row]] = {}
    for event in events:
        timed = {key: _Steps(value) for key, value in event.items() if key.endswith("Nanos") and value is not None}
        records.setdefault(str(event["source"]), []).append({**event, **timed, "requestId": "r1"})
    http = {"requestId": "r1", "route": "GET /a", "epochMillis": 1}
    snapshot = Snapshot(
        {"dropped": {}}, {"http": (http,), "sql": (), **{source: tuple(rows) for source, rows in records.items()}}
    )
    _Steps.taken = 0
    (finding,) = kind.evaluate(snapshot).findings
    assert len(finding.rows) == len(records["rest-client"]) + len(records.get("ai", ()))
    return _Steps.taken


def _many_connections(n: int) -> list[Row]:
    held = [connection(35, at_ms=40 * i) for i in range(n)]
    return [transaction(PLACE, 0, 40 * n), *held, *(call("/s", 40 * i + 30, 25) for i in range(n))]


def _many_transactions(n: int) -> list[Row]:
    opened = [transaction(PLACE, 40 * i, 40 * i + 35) for i in range(n)]
    return [*opened, *(call("/s", 40 * i + 30, 25) for i in range(n))]


def _many_statements(n: int) -> list[Row]:
    return [*_many_transactions(n), *(sql("read", 40 * i + 4) for i in range(n))]


def _many_ai_calls(n: int) -> list[Row]:
    models = [ai(80 * i + 70, 30) for i in range(n)]
    return [transaction(PLACE, 0, 80 * n), *models, *(call("/s", 80 * i + 30, 25) for i in range(n))]


@pytest.mark.parametrize("events", [_many_connections, _many_transactions, _many_statements, _many_ai_calls])
def test_the_work_for_one_request_grows_with_its_events_and_not_with_their_square(
    events: Callable[[int], list[Row]],
) -> None:
    # 4 times the events: 4 to 5 times the steps when they are sorted once, 16 times when each is held against all
    assert _steps_to_judge(events(400)) < 8 * _steps_to_judge(events(100))


def test_a_call_holds_the_first_recorded_of_the_connections_that_were_out_when_it_started() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders",
            transaction(PLACE, 0, 200),
            connection(40, at_ms=20), connection(90, at_ms=10, name="other"), connection(30, at_ms=100),
            call("/before", 40, 25), call("/at", 50, 30), call("/ended", 85, 25), call("/other", 120, 21),
            call("/last", 160, 30),
        )  # fmt: skip
    held = {row[1].rpartition("/")[2]: row[4] for row in run.cells()}
    # a connection is out from its checkout on and no longer at its release
    assert held == {"before": "90", "at": "40", "ended": "90", "other": "90", "last": "unknown"}


def test_of_two_transactions_as_long_the_first_recorded_one_has_the_call() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders", transaction(UPDATE, 20, 120), transaction(PLACE, 0, 100), call("/items", 80, 50)
        )
    assert "`app.stock:update:9` kept its transaction open" in run.only()["sentence"]


def test_sql_effect_none_is_not_treated_as_read_only() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST /api/orders",
            transaction(PLACE, 0, 100),
            {**sql("read"), "sql": "UPDATE orders SET total = ?", "sqlEffect": None},
            call("/items", 80, 50),
        )
    advice = run.only()["whatToCheck"][0]
    assert "No SQL write was recorded" not in advice
    assert "before the transaction begins or after it commits" in advice
