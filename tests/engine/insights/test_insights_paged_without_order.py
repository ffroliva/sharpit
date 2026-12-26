"""``paged-without-order`` evaluator: the row-limit verdict is read from the ``sql`` event's ``rowLimits`` key.

The key is set by hand here: the capture path does not compute it in 0.11.0, so the kind is switched on for these tests
and the report is read from a journal fed with events that carry a verdict. The verdict rules are tested in
``tests/engine/sqltext/test_row_limits.py``."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.kinds import paged_without_order
from sharpit.engine.collectors.insights.requests import Request
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.masking import Exposure, Masker

KIND = "paged-without-order"
PAGE = "select o1_0.id,o1_0.name from owner o1_0 limit ? offset ?"
OTHER_PAGE = "select p1_0.id from pet p1_0 limit ? offset ?"


@pytest.fixture(autouse=True)
def kind_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paged_without_order, "IMPLEMENTED", True)


def _only(rows: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(rows) == 1
    return rows[0]


class Run:
    """A journal fed with requests: each request holds the ``(statement, verdict)`` pairs a test names."""

    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(sources=("http", "sql"), masker=Masker(exposure, True))
        self.service = InsightsService(self.journal)
        self._requests = 0

    def request(
        self, path: str, *statements: tuple[str, str | None], failed: bool = False, provenance: str = "EXECUTION"
    ) -> None:
        self._requests += 1
        request_id = f"r{self._requests}"
        for sql, verdict in statements:
            self.journal.offer(
                {"source": "sql", "sql": sql, "requestId": request_id, "provenance": provenance, "failed": failed,
                 "rowLimits": verdict, "callSite": "app/owners.py:10"}
            )  # fmt: skip
        info = RequestInfo(request_id, "ctx", "GET", path, None, 0, 30_000_000)
        self.journal.offer(http_event(info, [], 1_000_000, 200, path))

    def report(self) -> Any:
        return self.service.report()

    def observations(self) -> list[dict[str, Any]]:
        return [o for o in self.report()["observations"] if o["kind"] == KIND]

    def check(self) -> dict[str, Any]:
        return next(c for c in self.report()["checks"] if c["kind"] == KIND)


# ported: PagedWithoutOrderTests.anUnorderedPageIsReportedPerRouteWithItsExecutionsAndRequestsButNotListedByDefault
def test_an_unordered_page_is_reported_per_route_but_not_listed_by_default() -> None:
    run = Run()
    for _ in range(4):
        run.request("/api/owners", (PAGE, "paged"), (PAGE, "paged"), (PAGE, "paged"))

    observation = _only(run.observations())
    assert observation["subject"] == "GET /api/owners"
    assert observation["status"] == "OBSERVED"
    assert observation["sentence"] == (
        "`GET /api/owners` ran a statement that limits rows without an `ORDER BY`, 12 times in 4 requests."
    )
    detail: Any = run.service.insight(str(observation["id"]))
    assert detail["columns"] == ["Request", "Executions", "Call site", "Statement"]
    assert len(detail["rows"]) == 4
    cells = detail["rows"][0]["cells"]
    assert cells[1] == "3"
    assert cells[2] == "app/owners.py:10"
    assert cells[3] == "select o1_0.id,o1_0.name from owner o1_0 limit ? offset ?"
    assert any("ORDER BY" in check for check in observation["whatToCheck"])
    assert any("key lookup" in text for text in observation["limitations"])
    assert any("arbitrary" in text for text in observation["limitations"])
    assert observation["listed"] is True
    assert observation["unlistedReason"] is None
    assert run.check()["status"] == "EVALUATED"
    assert run.check()["reason"] is None


# ported: PagedWithoutOrderTests.oneRequestIsInsufficient
def test_one_request_is_insufficient() -> None:
    run = Run()
    run.request("/api/owners", (PAGE, "paged"), (PAGE, "paged"))

    observation = _only(run.observations())
    assert observation["status"] == "INSUFFICIENT"
    assert observation["sentence"] == (
        "`GET /api/owners`: 1 of 2 requests needed to report a statement that limits rows without an `ORDER BY`."
    )


# ported: PagedWithoutOrderTests.aSortedPageIsNotReported
def test_a_statement_with_no_verdict_is_not_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/owners", ("select id from owner order by id limit ? offset ?", None))

    assert run.observations() == []
    assert run.check()["reason"] is None


# ported: PagedWithoutOrderTests.statementsThatCannotBeReadAreNamedInTheReasonAndNeverReported
def test_statements_that_cannot_be_read_are_named_in_the_reason_and_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "/api/owners",
            ("select id from owner where name like ? limit ? offset ?", "unreadable:shortened"),
            ("select id from owner where note = 'unclosed limit ?", "unreadable:unclosed-string"),
            ("select id from a union select id from b limit ?", "set-operation"),
        )

    assert run.observations() == []
    reason = run.check()["reason"]
    assert "6 SELECTs could not be read" in reason
    assert "SQL Trace shortened the statement text" in reason
    assert "3 statements with a UNION, INTERSECT, or EXCEPT are not read" in reason


# ported: PagedWithoutOrderTests.aFailedStatementIsNotCounted
def test_a_failed_statement_is_not_counted() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/owners", (PAGE, "paged"), failed=True)

    assert run.observations() == []


# ported: PagedWithoutOrderTests.aStatementWhoseOriginIsUnknownIsNotCounted
def test_a_statement_whose_origin_is_unknown_is_not_counted() -> None:
    event = {"sql": PAGE, "provenance": "UNKNOWN", "failed": False, "rowLimits": "paged", "callSite": "x:1"}
    request = Request("r1", "GET /api/owners", None, children={"sql": [dict[str, object](event)]})
    assert paged_without_order.evaluate_requests([request, request]).findings == []


# ported: PagedWithoutOrderTests.distinctStatementsOnOneRouteAreReportedSeparately
def test_distinct_statements_on_one_route_are_reported_separately() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", (PAGE, "paged"), (OTHER_PAGE, "paged"))

    assert len(run.observations()) == 2


# derived: scenario S2 (METADATA_ONLY withholds request ids)
def test_paged_without_order_not_applicable_when_ids_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    for _ in range(2):
        run.request("/api/owners", (PAGE, "paged"))

    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "withheld" in check["reason"]
    assert run.observations() == []


# derived: scenario S11 (a read of the report has no side effects with the kind active)
def test_runtime_insights_read_has_no_side_effects_with_paged_kind(no_side_effects: Any) -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", (PAGE, "paged"))

    report: Any = run.report()

    assert [o["status"] for o in report["observations"] if o["kind"] == KIND] == ["OBSERVED"]
    assert no_side_effects.violations == []
