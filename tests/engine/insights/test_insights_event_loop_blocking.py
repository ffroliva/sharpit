"""``event-loop-blocking``: statements of a synchronous driver on the loop, from the ``sql`` event's ``onEventLoop``."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture import outbound
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.fastapi_advisor.rules_async import RULES
from sharpit.engine.collectors.insights import text
from sharpit.engine.collectors.insights.kinds import event_loop_blocking
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.collectors.insights.sqlcapture import SqlCapture
from sharpit.engine.masking import Exposure, Masker

KIND = "event-loop-blocking"
SQL = "select * from orders"
SITE = "app.orders:find:12"
NOT_RECORDED = "No SQL statement is recorded here."


def _sql(on_loop: bool | None = True, *, site: str | None = SITE, sql: str = SQL, ms: float | None = 20) -> Any:
    return {
        "source": "sql", "sql": sql, "provenance": "EXECUTION", "failed": False, "callSite": site,
        "thread": "MainThread", "durationNanos": None if ms is None else int(ms * 1_000_000), "onEventLoop": on_loop,
    }  # fmt: skip


def _call(on_loop: bool | None = True, client: str = "httpx.Client", *, path: str = "/stock/{…}", ms: int = 500) -> Any:
    return {
        "source": "rest-client", "method": "GET", "host": "stock.test", "path": path, "status": 200,
        "clientType": client, "thread": "MainThread", "durationNanos": ms * 1_000_000, "onEventLoop": on_loop,
    }  # fmt: skip


ALL = ("http", "sql", "rest-client")


class Run:
    def __init__(
        self,
        exposure: Exposure = Exposure.MASKED,
        capture: SqlCapture | None = None,
        sources: tuple[str, ...] = ALL,
        hidden: str | None = None,
    ) -> None:
        self.journal = RuntimeJournal(sources=sources, masker=Masker(exposure, True))
        self.service = InsightsService(
            self.journal,
            sql_capture=lambda: capture or SqlCapture.capturing(),
            panel_enabled=lambda panel: panel != hidden,
        )
        self._requests = 0

    def request(self, path: str, *events: dict[str, object]) -> None:
        self._requests += 1
        request_id = f"r{self._requests}"
        for event in events:
            self.journal.offer(event | {"requestId": request_id})
        info = RequestInfo(request_id, "ctx", "GET", path, None, 0, 10_000_000)
        self.journal.offer(http_event(info, [], 1_000_000, 200, path))

    def observations(self) -> list[dict[str, Any]]:
        report: Any = self.service.report()
        return [o for o in report["observations"] if o["kind"] == KIND]

    def only(self) -> dict[str, Any]:
        found = self.observations()
        assert len(found) == 1
        return found[0]

    def cells(self) -> list[list[str]]:
        detail: Any = self.service.insight(str(self.only()["id"]))
        return [row["cells"] for row in detail["rows"]]

    def check(self) -> dict[str, Any]:
        report: Any = self.service.report()
        return next(c for c in report["checks"] if c["kind"] == KIND)


# ported: JournalFactObservationsTests.eventLoopBlockingCountsStatementsStartedOnAnEventLoopAndDoesNotApplyToSpringMvc
def test_a_site_that_held_the_loop_in_three_requests_recurs_and_is_reported_with_its_time() -> None:
    run = Run()
    run.request("/orders", _sql(ms=20), _sql(ms=100))
    run.request("/orders", _sql(ms=30))
    run.request("/orders", _sql(ms=50))

    found = run.only()
    assert found["subject"] == "GET /orders"
    assert found["status"] == "OBSERVED"
    assert found["listed"] is True
    assert (found["eligible"], found["affected"]) == (3, 3)
    assert found["sentence"] == (
        "`GET /orders` started 4 SQL statements of a synchronous driver on an event-loop thread, 200 ms in all and up "
        "to 100 ms for one, in 3 of 3 requests that captured this SQL site, at `app.orders:find:12`; it recurs."
    )
    assert found["exemplarRequestIds"] == ["r1", "r2", "r3"]
    detail: Any = run.service.insight(str(found["id"]))
    assert detail["columns"] == ["Request", "Thread", "Statement", "Time (ms)"]
    assert run.cells() == [
        ["r1", "MainThread", SQL, "20"],
        ["r1", "MainThread", SQL, "100"],
        ["r2", "MainThread", SQL, "30"],
        ["r3", "MainThread", SQL, "50"],
    ]


@pytest.mark.parametrize("requests", [1, 2])
def test_one_statement_is_enough_and_is_said_to_recur_only_from_three_requests(requests: int) -> None:
    run = Run()
    for _ in range(requests):
        run.request("/orders", _sql(ms=900))
    found = run.only()
    assert found["status"] == "OBSERVED"
    assert found["listed"] is True
    assert found["unlistedReason"] is None
    assert found["sentence"].endswith(" that captured this SQL site, at `app.orders:find:12`.")


def test_a_site_that_looks_like_a_secret_hides_only_what_follows_it() -> None:
    run = Run()
    run.request("/orders", _sql(site="app.auth:password:12"))
    sentence = run.only()["sentence"]
    assert "in 1 of 1 request that captured this SQL site, at `app.auth:" in sentence
    assert "password" not in sentence


@pytest.mark.parametrize("on_loop", [False, None])
def test_a_statement_that_is_not_known_to_hold_the_loop_is_no_finding(on_loop: bool | None) -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql(on_loop))
    assert run.observations() == []


# ported: EventLoopBlockingTests.unknownIssuingKindsAreUnassessedAndSpringClientLabelsDoNotClaimQuarkusParity
def test_statements_that_do_not_say_where_they_ran_are_unassessed() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql(None))
    without_the_key = _sql()
    del without_the_key["onEventLoop"]
    run.request("/orders", without_the_key)
    check = run.check()
    assert check["eligibleRequests"] == 0
    assert "4 blocking-capable calls had no classified issuing thread and could not be assessed." in check["reason"]


def test_http_calls_that_do_not_say_where_they_ran_are_unassessed() -> None:
    run = Run()
    run.request("/remote", _call(None))
    assert run.check()["eligibleRequests"] == 0
    assert "1 blocking-capable call had no classified issuing thread" in run.check()["reason"]


def test_a_statement_that_was_only_prepared_did_not_hold_the_loop() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql() | {"provenance": "PREPARATION"})
    assert run.observations() == []
    assert run.check()["eligibleRequests"] == 0


def test_a_check_that_assessed_every_statement_names_none_as_unassessed() -> None:
    run = Run()
    run.request("/orders", _sql(False))
    assert run.check()["reason"] is None


# ported: EventLoopBlockingTests.nativeBlockingClientTypesOnAnIssuingEventLoopAreEvidenceWithoutSql
@pytest.mark.parametrize("client", ["httpx.Client", "requests", "urllib3", "urllib.request"])
def test_a_synchronous_http_client_on_the_loop_is_evidence_without_sql(client: str) -> None:
    run = Run(sources=("http", "rest-client"))
    run.request("/loop", _call(client=client))
    found = run.only()
    assert found["sentence"] == (
        f"`GET /loop` started 1 {client} call on an event-loop thread, 500 ms in all and up to 500 ms for one, in 1 of "
        "1 request that captured this client site, at `GET stock.test/stock/{…}`."
    )
    assert found["exemplarRequestIds"] == ["r1"]
    assert run.cells() == [["r1", "MainThread", "GET stock.test/stock/{…}", "500"]]
    detail: Any = run.service.insight(str(found["id"]))
    assert detail["columns"] == ["Request", "Thread", "HTTP call", "Time (ms)"]
    assert run.check()["eligibleRequests"] == 1
    assert "sql" in run.check()["reason"]


# ported: EventLoopBlockingTests.reactiveCompletionNamesAndWorkerOffloadsCannotBecomeBlockingHttpEvidence
def test_async_clients_and_calls_in_a_worker_thread_are_no_evidence() -> None:
    run = Run()
    run.request("/worker", _call(False, "requests"))
    run.request("/async", _call(True, "httpx.AsyncClient"))
    run.request("/aiohttp", _call(True, "aiohttp"))
    run.request("/unknown", _call(True, "unknown"))
    assert run.observations() == []
    assert run.check()["eligibleRequests"] == 1
    assert run.check()["reason"] is None


# ported: EventLoopBlockingTests.eitherHiddenChannelLeavesTheOtherChannelsFactsAndEligibilityIntact
@pytest.mark.parametrize(
    ("off", "subject", "named"),
    [
        ({"hidden": "sql-trace"}, "GET /remote", "sql"),
        ({"sources": ("http", "sql")}, "GET /sql", "Without the rest-client source"),
    ],
    ids=["the SQL Trace panel is off", "the rest-client source is off"],
)
def test_a_hidden_source_leaves_the_facts_of_the_other_intact(off: dict[str, Any], subject: str, named: str) -> None:
    run = Run(**off)
    run.request("/remote", _call())
    run.request("/sql", _sql())
    run.request("/no-calls")
    assert run.only()["subject"] == subject
    assert run.check()["eligibleRequests"] == 1
    assert named in (run.check()["reason"] or "")


# ported: EventLoopBlockingTests.absentJdbcCaptureDoesNotMakeRetainedHttpCallsUnavailable
def test_an_absent_sql_capture_does_not_make_retained_http_calls_unavailable() -> None:
    run = Run(capture=SqlCapture.not_recorded(NOT_RECORDED))
    run.request("/remote", _call())
    assert run.check()["status"] == "EVALUATED"
    assert NOT_RECORDED in run.check()["reason"]
    assert "1 httpx.Client call " in run.only()["sentence"]


def test_without_either_source_the_check_is_not_applicable() -> None:
    run = Run(sources=("http",))
    run.request("/remote")
    assert run.check()["status"] == "NOT_APPLICABLE"
    assert run.check()["reason"] == "No supported blocking-call source is recorded and visible."


def test_the_advice_for_an_http_call_names_an_async_client_and_a_worker_thread() -> None:
    run = Run()
    run.request("/remote", _call())
    found = run.only()
    thread, client, wait, static = found["whatToCheck"]
    assert "`def` instead of `async def`" in thread
    assert "`run_in_threadpool`" in thread
    assert "`httpx.AsyncClient`" in client
    assert "`aiohttp`" in client
    assert "serves no other request" in wait
    assert "FASTAPI-ASYNC-002" in static
    assert outbound.LIMITATION in found["limitations"]


# ported: EventLoopBlockingTests.eligibleUnitsAreAUnionButEachFindingUsesOnlyItsCapturedSitePopulation
def test_eligible_requests_are_a_union_of_both_sources_but_each_finding_uses_its_own_site() -> None:
    run = Run()
    run.request("/mixed", _sql(), _call())
    run.request("/mixed", _sql())
    run.request("/mixed", _call(False))
    run.request("/mixed")
    assert run.check()["eligibleRequests"] == 3
    rows = {row["sentence"].rsplit("`", 2)[1]: (row["affected"], row["eligible"]) for row in run.observations()}
    assert rows == {SITE: (2, 2), "GET stock.test/stock/{…}": (1, 2)}


def test_eligible_requests_are_a_union_but_each_finding_uses_only_its_captured_site_population() -> None:
    run = Run()
    other = "app.stock:load:7"
    run.request("/mixed", _sql(), _sql(site=other))
    run.request("/mixed", _sql())
    run.request("/mixed", _sql(False, site=other))
    run.request("/mixed")

    assert run.check()["eligibleRequests"] == 3
    rows = {row["sentence"].rsplit("`", 2)[1]: (row["affected"], row["eligible"]) for row in run.observations()}
    assert rows == {SITE: (2, 2), other: (1, 2)}


# ported: EventLoopBlockingTests.missingRestSourceDoesNotDiscardExecutedJdbcAndRequestsWithoutCallsAreNotEligible
def test_requests_without_statements_are_not_eligible() -> None:
    run = Run()
    run.request("/orders", _sql())
    run.request("/no-calls")
    assert run.check()["eligibleRequests"] == 1
    assert "1 SQL statement " in run.only()["sentence"]


# ported: EventLoopBlockingTests.r2SqlOnlyCaptureGapsAreUnavailableRatherThanInsufficient
def test_a_capture_gap_is_unavailable_rather_than_insufficient() -> None:
    run = Run(capture=SqlCapture.not_recorded(NOT_RECORDED), sources=("http", "sql"))
    run.request("/no-calls")
    check = run.check()
    assert check["status"] == "UNAVAILABLE"
    assert check["reason"] == NOT_RECORDED
    assert check["eligibleRequests"] == 0


# ported: EventLoopBlockingTests.r2SqlOnlyCaptureGapsDoNotEraseRetainedJdbcExecutions
def test_a_capture_gap_does_not_erase_retained_statements() -> None:
    run = Run(capture=SqlCapture.not_recorded(NOT_RECORDED), sources=("http", "sql"))
    run.request("/orders", _sql())
    assert run.check()["status"] == "EVALUATED"
    assert "1 SQL statement " in run.only()["sentence"]


def test_a_request_that_ran_one_site_on_and_off_the_loop_counts_once() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql(False), _sql(), _sql(False))
    found = run.only()
    assert (found["eligible"], found["affected"]) == (3, 3)
    assert "started 3 SQL statements" in found["sentence"]


def test_without_a_call_site_the_statement_is_the_site() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql(site=None), _sql(site=None, sql="select id from stock"))
    assert sorted(row["sentence"].rsplit(", at ", 1)[1] for row in run.observations()) == [
        "`select * from orders`; it recurs.",
        "`select id from stock`; it recurs.",
    ]


def test_the_text_of_a_statement_is_built_once_however_often_it_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full journal can hold 50,000 runs of one statement: a text per run took the report 11 seconds."""
    built: list[str] = []
    shape = text.display_shape
    monkeypatch.setattr(text, "display_shape", lambda sql: built.append(sql) or shape(sql))
    run = Run()
    once = "select id from built_once"
    for _ in range(3):
        run.request("/orders", *[_sql(sql=once)] * 50)
    assert run.only()["evidenceRows"] == 20
    assert built.count(once) <= 1


def test_routes_are_reported_apart() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql())
        run.request("/stock", _sql())
    assert sorted(row["subject"] for row in run.observations()) == ["GET /orders", "GET /stock"]


def test_a_time_that_was_not_measured_is_unknown_and_the_total_a_lower_bound() -> None:
    run = Run()
    for ms in (20, 30, None):
        run.request("/orders", _sql(ms=ms))
    assert run.cells()[2][3] == "unknown"
    assert ", at least 50 ms in all and at least 30 ms for one, " in run.only()["sentence"]


def test_without_any_measured_time_the_sentence_names_none() -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql(ms=None))
    assert " ms" not in run.only()["sentence"]


def test_the_advice_names_the_fixes_their_cost_and_that_other_requests_wait() -> None:
    run = Run()
    run.request("/orders", _sql())
    advice = run.only()["whatToCheck"]
    assert len(advice) == 4
    thread, driver, wait, static = advice
    assert "`def` instead of `async def`" in thread
    assert "`run_in_threadpool`" in thread
    assert "size of the connection pool" in thread
    assert "`check_same_thread`" in thread
    assert "`create_async_engine`" in driver
    assert "lazy load" in driver
    assert "serves no other request" in wait
    assert "how many requests waited is not measured" in wait
    assert "FASTAPI-ASYNC-002" in static


def test_the_fixed_texts_are_masked_once_for_all_findings_and_shown_as_written() -> None:
    """A finding per route and call site repeats them: 1,400 findings masked them 9,800 times."""
    run = Run()
    for route in range(20):
        run.request(f"/orders{route}", _sql())
    masked: list[str] = []
    mask = run.service._mask
    run.service._mask = lambda text: masked.append(text) or mask(text)
    rows = run.observations()
    fixed = [*event_loop_blocking.WHAT_TO_CHECK, *event_loop_blocking.LIMITATIONS]
    assert len(rows) == 20
    assert {text: masked.count(text) for text in fixed} == dict.fromkeys(fixed, 1)
    assert [*rows[0]["whatToCheck"], *rows[0]["limitations"]] == fixed


def test_the_advisor_rule_it_points_to_exists() -> None:
    assert "FASTAPI-ASYNC-002" in {rule.id for rule in RULES}


@pytest.mark.parametrize(
    "words",
    ["start-up", "test client", "background task", "fetching its rows", "file access", "WebSocket", "still running"],
)
def test_the_limitations_say_what_is_and_is_not_counted(words: str) -> None:
    run = Run()
    for _ in range(3):
        run.request("/orders", _sql())
    assert words in " ".join(run.only()["limitations"])


def test_metadata_only_exposure_withholds_the_check() -> None:
    run = Run(Exposure.METADATA_ONLY)
    for _ in range(3):
        run.request("/orders", _sql())
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "Request ids are withheld at METADATA_ONLY exposure" in check["reason"]
