"""``large-result-set``: SELECTs that return many rows, from the ``sql`` event's ``rowCount`` and masked text."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.masking import Exposure, Masker

KIND = "large-result-set"
ALL = "select id, name from villain"
PAGE = "select id, amount from records where user_id = ? order by id limit ?"
TOTALS = "select amount, type from records where user_id = ?"


def _select(sql: str, rows: int | None, site: str = "app/villains.py:46") -> dict[str, object]:
    return {
        "source": "sql", "sql": sql, "provenance": "EXECUTION", "failed": False, "durationNanos": 3_000_000,
        "callSite": site, "rowCount": rows,
    }  # fmt: skip


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(sources=("http", "sql"), masker=Masker(exposure, True))
        self.service = InsightsService(self.journal)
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

    def check(self) -> dict[str, Any]:
        report: Any = self.service.report()
        return next(c for c in report["checks"] if c["kind"] == KIND)


# ported: LargeResultSetTests.unpaginatedLargeFetchAndGrowthAreReportedWhileBoundedSmallPageIsNot
def test_an_unpaginated_large_fetch_and_its_growth_are_reported_while_a_bounded_small_page_is_not() -> None:
    run = Run()
    for rows in (200, 550, 900):
        run.request("/api/villains", _select(ALL, rows))
    for _ in range(3):
        run.request("/api/villains/page", _select("select id, name from villain order by id limit ?", 20))

    found = run.only()
    assert found["subject"] == "GET /api/villains"
    assert found["status"] == "OBSERVED"
    assert found["listed"] is True
    assert found["sentence"] == (
        "`GET /api/villains` fetched up to 900 rows from `select id, name from villain` without a row limit in 2 of 3 "
        "requests, growing from 200 to 900 rows across this run."
    )
    assert any("SQL joins can multiply rows" in text for text in found["limitations"])
    detail: Any = run.service.insight(str(found["id"]))
    assert detail["columns"] == ["Request", "Max rows", "Executions", "Time (ms)", "Call site"]
    assert [row["cells"] for row in detail["rows"]] == [
        ["r3", "900", "1", "3.0", "app/villains.py:46"],
        ["r2", "550", "1", "3.0", "app/villains.py:46"],
    ]


# ported: LargeResultSetTests.unboundedCompanionScanBesideBoundedPageOnSameTableIsReported
def test_an_unbounded_companion_scan_beside_a_bounded_page_on_the_same_table_is_reported() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/records", _select(PAGE, 20), _select(TOTALS, 180))

    found = run.only()
    assert found["subject"] == "GET /api/records"
    assert found["status"] == "OBSERVED"
    assert found["listed"] is True
    assert "alongside a bounded 20-row page query on the same table" in found["sentence"]
    assert "SQL aggregate" in found["whatToCheck"][0]


@pytest.mark.parametrize(
    ("page", "scan"),
    [
        (_select(PAGE, 20), _select(TOTALS, 99)),  # under 100 rows
        (_select(PAGE, 40), _select(TOTALS, 180)),  # under five times the page
        (_select(PAGE, 20), _select("select count(*) from records group by type", 180)),  # an aggregate
        (_select(PAGE, 20), _select("select amount from invoices", 180)),  # another table
        (_select(PAGE, 20), _select("select amount from records limit ?", 180)),  # bounded too
        (_select('select id from ? limit ?', 20), _select("select amount from public.?", 180)),
        (_select("select id from public.? limit ?", 20), _select("select amount from public.?", 180)),
    ],
    ids=["few-rows", "near-page-size", "aggregate", "other-table", "bounded", "masked-name", "masked-names"],
)  # fmt: skip
def test_a_scan_that_is_no_companion_of_a_page_is_not_reported(
    page: dict[str, object], scan: dict[str, object]
) -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/records", page, scan)
    assert run.check()["eligibleRequests"] == 2
    assert run.observations() == []


# ported: LargeResultSetTests.writableCtesAndShrinkingRowCountsDoNotTriggerFalseClaims
def test_writable_ctes_and_shrinking_row_counts_do_not_trigger_false_claims() -> None:
    run = Run()
    purge = (
        "with expired as (select id from events where ts < ?) delete from events where id in (select id from expired)"
    )
    for _ in range(3):
        run.request("/api/cleanup", _select(purge, 750))
    for rows in (900, 600, 150):
        run.request("/api/shrinking", _select(ALL, rows))

    found = run.only()
    assert found["subject"] == "GET /api/shrinking"
    assert "fetched up to 900 rows" in found["sentence"]
    assert "growing" not in found["sentence"]


def test_a_result_that_dipped_is_not_called_growing() -> None:
    run = Run()
    for rows in (200, 150, 900):
        run.request("/api/villains", _select(ALL, rows))
    assert "growing" not in run.only()["sentence"]


def test_a_page_over_100_rows_is_not_the_bounded_page_a_scan_is_compared_with() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/records", _select(PAGE, 110), _select(TOTALS, 600))
    assert "alongside a bounded" not in run.only()["sentence"]


# ported: LargeResultSetTests.truncatedSqlOnlyQualifiesWhenSelectIsAWholeKeyword
def test_truncated_sql_only_qualifies_when_select_is_a_whole_keyword() -> None:
    run = Run()
    run.request("/api/function", _select("select_data(…", 900))
    run.request("/api/query", _select("/* trace */ SELECT id from orders where id in (…", 900))
    assert [o["subject"] for o in run.observations()] == ["GET /api/query"]


# ported: LargeResultSetTests.nullRowCountsAndPreparationsAreCountedInReasonRatherThanTreatedAsZeroRows
def test_unknown_row_counts_are_counted_in_the_reason_rather_than_treated_as_zero_rows() -> None:
    run = Run()
    run.request("/api/unknown", _select("select id from orders", None))

    assert run.observations() == []
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["eligibleRequests"] == 0
    assert check["reason"] == (
        "No eligible work was recorded for this check. 1 executed SELECT statement had no exact row count and is "
        "not judged: sharpit records one for psycopg, asyncpg and PyMySQL results that are not streamed."
    )


def test_a_failed_select_is_neither_judged_nor_counted_as_unknown() -> None:
    run = Run()
    run.request("/api/orders", _select(ALL, None) | {"failed": True})
    assert "row count" not in str(run.check()["reason"])


@pytest.mark.parametrize(("rows", "listed"), [(1_999, False), (2_000, True)])
def test_one_request_is_insufficient_and_listed_only_from_2000_rows(rows: int, listed: bool) -> None:
    run = Run()
    run.request("/api/villains", _select(ALL, rows), _select(ALL, 100))
    found = run.only()
    assert found["status"] == "INSUFFICIENT"
    assert found["listed"] is listed
    assert f"({rows + 100} rows across 2 executions)" in found["sentence"]
    assert found["sentence"].endswith("in 1 of 1 request (2 requests needed to establish a recurring pattern).")


def test_a_bounded_large_page_is_asked_about_its_page_size_and_joins() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/villains", _select("select id from villain limit ?", 500))
    found = run.only()
    assert "without a row limit" not in found["sentence"]
    assert found["whatToCheck"][0].startswith("Check whether a join is multiplying rows")


def test_a_masked_value_that_may_hide_the_row_limit_is_never_called_unlimited() -> None:
    """Masking hides what follows a sensitive predicate, so a ``LIMIT`` after it is not in the journal."""
    run = Run()
    for _ in range(2):
        run.request("/api/users", _select("select id from users where password = ? limit ?", 600))
    found = run.only()
    assert "without a row limit" not in found["sentence"]
    assert "fetched up to 600 rows from a statement with a masked value in 2 of 2 requests." in found["sentence"]


def test_a_masked_value_that_may_hide_the_row_limit_is_no_companion_scan() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/users", _select("select id from users limit ?", 20),
                    _select("select id from users where password = ? limit ?", 200))  # fmt: skip
    assert run.observations() == []


def test_the_check_does_not_apply_when_request_ids_are_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.request("/api/villains", _select(ALL, 900))
    assert run.check()["status"] == "NOT_APPLICABLE"
    assert "Request ids are withheld" in run.check()["reason"]
