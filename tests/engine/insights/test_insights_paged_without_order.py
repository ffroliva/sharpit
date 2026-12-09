"""``paged-without-order`` through the real capture path: statements reach the journal as the SQL hook records them
(``dispatch.deliver``), so the ``rowLimits`` verdict is never set by hand."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import RequestInfo  # noqa: E402
from sharpit.engine.capture.exchanges import http_event  # noqa: E402
from sharpit.engine.capture.journal import RuntimeJournal  # noqa: E402
from sharpit.engine.collectors.insights.kinds import paged_without_order  # noqa: E402
from sharpit.engine.collectors.insights.requests import Request  # noqa: E402
from sharpit.engine.collectors.insights.service import InsightsService, insights_service  # noqa: E402
from sharpit.engine.masking import Exposure, Masker  # noqa: E402
from sharpit.engine.sources import dispatch  # noqa: E402
from sharpit.engine.sqltext import Dialect  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

KIND = "paged-without-order"
PAGE = "select o1_0.id,o1_0.name from owner o1_0 limit ? offset ?"
LOCAL = ("127.0.0.1", 50000)


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _only(rows: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(rows) == 1
    return rows[0]


class Run:
    """An installed app whose routes deliver the statements a test names, once per request."""

    def __init__(self, **options: Any) -> None:
        self.app = FastAPI()
        self.engine = sa.create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=sa.pool.StaticPool
        )
        self.handle = install(
            self.app, enabled="ON", show_banner=False, config_scan=False, engines=[self.engine], **options
        )
        self.client: Any = TestClient(self.app, base_url="http://localhost", client=LOCAL)
        self._plans: dict[str, list[tuple[str, bool, Dialect]]] = {}

    def request(self, path: str, *statements: str, failed: bool = False, dialect: Dialect = Dialect.SQLITE) -> None:
        if path not in self._plans:
            self._plans[path] = []
            self.app.add_api_route(path, self._handler(path), methods=["GET"])
        self._plans[path] = [(s, failed, dialect) for s in statements]
        assert self.client.get(path).status_code == 200

    def _handler(self, path: str) -> Any:
        def handler() -> dict[str, bool]:
            for sql, failed, dialect in self._plans[path]:
                error = RuntimeError("failed") if failed else None
                event = dispatch.SqlEvent(
                    "sqlalchemy", sql, None, False, None, 0, 1000, 1, error, "c1", None, dialect
                )  # fmt: skip
                dispatch.deliver(event, [self.handle.context])
            return {"ok": True}

        return handler

    def report(self) -> Any:
        return insights_service(self.handle.context).report()

    def observations(self) -> list[dict[str, Any]]:
        return [o for o in self.report()["observations"] if o["kind"] == KIND]

    def check(self) -> dict[str, Any]:
        return next(c for c in self.report()["checks"] if c["kind"] == KIND)


# ported: PagedWithoutOrderTests.anUnorderedPageIsReportedPerRouteWithItsExecutionsAndRequestsButNotListedByDefault
def test_an_unordered_page_is_reported_per_route_but_not_listed_by_default() -> None:
    run = Run()
    for _ in range(4):
        run.request("/api/owners", PAGE, PAGE, PAGE)

    observation = _only(run.observations())
    assert observation["subject"] == "GET /api/owners"
    assert observation["status"] == "OBSERVED"
    assert observation["sentence"] == (
        "`GET /api/owners` ran a statement that limits rows without an `ORDER BY`, 12 times in 4 requests."
    )
    detail: Any = insights_service(run.handle.context).insight(str(observation["id"]))
    assert detail["columns"] == ["Request", "Executions", "Call site", "Statement"]
    assert len(detail["rows"]) == 4
    cells = detail["rows"][0]["cells"]
    assert cells[1] == "3"
    assert cells[3] == "select o1_0.id,o1_0.name from owner o1_0 limit ? offset ?"
    assert any("ORDER BY" in check for check in observation["whatToCheck"])
    assert any("key lookup" in text for text in observation["limitations"])
    assert any("arbitrary" in text for text in observation["limitations"])
    assert observation["listed"] is False
    assert observation["unlistedReason"]
    assert run.check()["status"] == "EVALUATED"
    assert run.check()["reason"] is None


# ported: PagedWithoutOrderTests.oneRequestIsInsufficient
def test_one_request_is_insufficient() -> None:
    run = Run()
    run.request("/api/owners", PAGE, PAGE)

    observation = _only(run.observations())
    assert observation["status"] == "INSUFFICIENT"
    assert observation["sentence"] == (
        "`GET /api/owners`: 1 of 2 requests needed to report a statement that limits rows without an `ORDER BY`."
    )


# ported: PagedWithoutOrderTests.aSortedPageIsNotReported
def test_a_sorted_page_is_not_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/owners", "select id from owner order by id limit ? offset ?")

    assert run.observations() == []


# ported: PagedWithoutOrderTests.aStatementWhoseOrderByIsOnlyInASubqueryIsReported
def test_an_order_by_only_in_a_subquery_is_reported() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", "select * from (select id from owner order by id) o limit ? offset ?")

    observation = _only(run.observations())
    assert observation["status"] == "OBSERVED"


# ported: PagedWithoutOrderTests.aKeyLookupWithOnlyEqualitiesIsNotReportedButAnOffsetOrAnOrFilterIs
def test_a_key_lookup_is_not_reported_but_an_offset_or_an_or_filter_is() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/lookup", "select c1_0.id from c c1_0 where c1_0.a=? and c1_0.b=? limit ?")
        run.request("/api/offset", "select c1_0.id from c c1_0 where c1_0.a=? limit ? offset ?")
        run.request("/api/or", "select c1_0.id from c c1_0 where c1_0.a=? or c1_0.b=? limit ?")

    assert sorted(o["subject"] for o in run.observations()) == ["GET /api/offset", "GET /api/or"]


# ported: PagedWithoutOrderTests.countsExistsAndLiteralLimitOfOneAreNotReported
def test_counts_exists_and_literal_limit_of_one_are_not_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "/api/owners",
            "select count(*) from owner limit ?",
            "select 1 from owner where id > ? limit ?",
            "select id from owner where id > ? limit 1",
        )

    assert run.observations() == []
    assert run.check()["reason"] is None


# ported: PagedWithoutOrderTests.statementsThatCannotBeReadAreNamedInTheReasonAndNeverReported
def test_statements_that_cannot_be_read_are_named_in_the_reason_and_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "/api/owners",
            "select id from owner where name like ? limit ? offset ?" + "…",
            "select id from owner where note = 'unclosed limit ?",
            "select id from a union select id from b limit ?",
            "insert into owner (name) values (?)",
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
        run.request("/api/owners", PAGE, failed=True)

    assert run.observations() == []


# ported: PagedWithoutOrderTests.aStatementEndingInAHashDoesNotFailTheReport
def test_a_statement_ending_in_a_hash_does_not_fail_the_report() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", "select id from owner limit ? offset ? #", PAGE, dialect=Dialect.MYSQL_FAMILY)

    observations = run.observations()
    assert len(observations) == 2
    assert {o["status"] for o in observations} == {"OBSERVED"}


# ported: PagedWithoutOrderTests.aStatementWhoseOriginIsUnknownIsNotCounted
def test_a_statement_whose_origin_is_unknown_is_not_counted() -> None:
    event = {"sql": PAGE, "provenance": "UNKNOWN", "failed": False, "rowLimits": "paged", "callSite": "x:1"}
    request = Request("r1", "GET /api/owners", None, children={"sql": [dict[str, object](event)]})
    assert paged_without_order.evaluate_requests([request, request]).findings == []


# ported: PagedWithoutOrderTests.aLimitOfOneAndALimitOfTenOnOneRouteAreJudgedSeparately
def test_a_limit_of_one_and_a_limit_of_ten_on_one_route_are_judged_separately() -> None:
    run = Run()
    for _ in range(2):
        run.request(
            "/api/owners", "select id from owner where id > ? limit 1", "select id from owner where id > ? limit 10"
        )

    observation = _only(run.observations())
    assert "2 times in 2 requests" in observation["sentence"]


# ported: PagedWithoutOrderTests.distinctStatementsOnOneRouteAreReportedSeparately
def test_distinct_statements_on_one_route_are_reported_separately() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", PAGE, "select id from pet limit ? offset ?")

    assert len(run.observations()) == 2


# derived: scenario S2 (METADATA_ONLY withholds request ids)
def test_paged_without_order_not_applicable_when_ids_withheld() -> None:
    run = Run(expose_values="METADATA_ONLY")
    for _ in range(2):
        run.request("/api/owners", PAGE)

    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "withheld" in check["reason"]
    assert run.observations() == []


# derived: scenario S4 (a sensitive predicate cuts the masked text; the verdict is read before masking)
def test_sensitive_predicate_keeps_verdict_and_masks_statement() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/owners", "select id from orders where api_key = 'k-secret-123' and created > ? limit 10")

    observation = _only(run.observations())
    assert observation["status"] == "OBSERVED"
    detail: Any = insights_service(run.handle.context).insight(str(observation["id"]))
    assert "k-secret-123" not in str(detail)
    assert "limit" not in str(detail["rows"][0]["cells"][3])
    assert any("sensitive predicate" in text for text in observation["limitations"])


# derived: scenario S9 (SQLAlchemy .limit() and .offset() are bound parameters)
def test_sqlalchemy_limit_offset_is_reported() -> None:
    run = Run()
    owner = sa.table("owner", sa.column("id"))
    with run.engine.begin() as conn:
        conn.execute(sa.text("create table owner (id integer primary key)"))

    @run.app.get("/api/orm")
    def orm() -> dict[str, bool]:
        with run.engine.connect() as conn:
            conn.execute(sa.select(owner.c.id).where(owner.c.id > 0).limit(5).offset(10))
        return {"ok": True}

    for _ in range(2):
        assert run.client.get("/api/orm").status_code == 200

    observation = _only(run.observations())
    assert observation["subject"] == "GET /api/orm"
    assert observation["status"] == "OBSERVED"


# derived: scenario S11 (a read of the report has no side effects with the kind active)
def test_runtime_insights_read_has_no_side_effects_with_paged_kind(no_side_effects: Any) -> None:
    journal = RuntimeJournal(sources=("http", "sql"), masker=Masker(Exposure.MASKED, True))
    for number in (1, 2):
        request_id = f"r{number}"
        journal.offer(
            {"source": "sql", "sql": PAGE, "requestId": request_id, "provenance": "EXECUTION", "failed": False,
             "rowLimits": "paged"}
        )  # fmt: skip
        info = RequestInfo(request_id, "ctx", "GET", "/api/owners", None, 0, 30_000_000)
        journal.offer(http_event(info, [], 1_000_000, 200, "/api/owners"))

    report: Any = InsightsService(journal).report()

    assert [o["status"] for o in report["observations"] if o["kind"] == KIND] == ["OBSERVED"]
    assert no_side_effects.violations == []
