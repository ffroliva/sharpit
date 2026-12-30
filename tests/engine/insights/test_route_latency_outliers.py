"""Ported route latency outlier comparisons over the retained HTTP journal."""

from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi.testclient import TestClient
from tests.engine.insights.test_insights_k1 import ORDERS, Run

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_journal import sql_tables
from sharpit.engine.collectors.insights import snapshot as snapshot_module
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.snapshot import project

API = "/sharpit/api/runtime-insights"
KIND = "route-latency-outliers"


def _row(run: Run) -> dict[str, Any] | None:
    return next((row for row in run.report()["observations"] if row["kind"] == KIND), None)


def _evaluate_child_evidence(
    source: str,
    evidence: dict[str, object] | None,
    supporting_evidence: tuple[str, dict[str, object]] | None = None,
    baseline_evidence: dict[str, object] | None = None,
    baseline_source: str | None = None,
) -> Any | None:
    sources = {"http", "sql", "connection", "cache", "rest-client", "orm"}
    journal = RuntimeJournal(sources=sources)
    for index, duration in enumerate((350, 15, 15, 15, 15, 15, 240), start=1):
        start = index * 1_000_000_000
        route = ORDERS.partition(" ")[2]
        info = RequestInfo(f"r{index}", "ctx", "GET", "/api/orders/42", route, start, start + duration * 1_000_000)
        journal.offer(http_event(info, [], 1_700_000_000_000 + index * 1000, 200, route))
    if evidence is not None:
        journal.offer({**evidence, "source": source, "requestId": "r7"})
    if baseline_evidence is not None:
        journal.offer({**baseline_evidence, "source": baseline_source or source, "requestId": "r6"})
    if supporting_evidence is not None:
        journal.offer({**supporting_evidence[1], "source": supporting_evidence[0], "requestId": "r7"})
    observation = next(kind for kind in KINDS if kind.kind == KIND)
    findings = observation.evaluate(project(journal)).findings
    return findings[0] if findings else None


def _record_optional_sources(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        snapshot_module,
        "PRODUCED_SOURCES",
        snapshot_module.PRODUCED_SOURCES | {"connection", "cache", "rest-client", "orm"},
    )


def test_connection_evidence_requires_a_recorded_child_and_reports_wait(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    assert _evaluate_child_evidence("connection", None) is None
    finding = _evaluate_child_evidence("connection", {"waitNanos": 20_000_000})
    assert finding is not None
    assert "20 ms connection wait" in finding.sentence


def test_the_check_names_the_unmeasured_connection_wait_beside_recorded_http_calls(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    calls = ("rest-client", {"durationNanos": 1_000_000})
    finding = _evaluate_child_evidence("connection", {"waitNanos": None}, calls)
    assert finding is not None
    assert "A wait for a pooled connection is not measured and can be part of it" in finding.what_to_check[-1]


def test_an_unmeasured_connection_wait_is_no_difference(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence("connection", {"waitNanos": None}, ("cache", {"operation": "MISS"}))
    assert finding is not None
    assert not [row for row in finding.rows if row[0].startswith("Connection wait")]


def test_cache_evidence_requires_a_recorded_child_and_reports_misses(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    assert _evaluate_child_evidence("cache", None) is None
    finding = _evaluate_child_evidence("cache", {"operation": "MISS"})
    assert finding is not None
    assert "+1 cache miss" in finding.sentence


def test_rest_evidence_requires_a_recorded_child_and_reports_calls(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    assert _evaluate_child_evidence("rest-client", None) is None
    finding = _evaluate_child_evidence("rest-client", {"durationNanos": 12_000_000})
    assert finding is not None
    assert "+1 REST client call (+12 ms)" in finding.sentence


def test_rest_evidence_compares_duration_when_call_counts_match(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence(
        "rest-client",
        {"durationNanos": 15_000_000},
        baseline_evidence={"durationNanos": 1_000_000},
    )
    assert finding is not None
    assert "+14 ms in REST client calls" in finding.sentence


def test_orm_evidence_requires_a_recorded_child_and_reports_flushes(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    assert _evaluate_child_evidence("orm", None) is None
    finding = _evaluate_child_evidence("orm", {"flushes": 1, "partialFlushes": 1, "entitiesInContext": 8})
    assert finding is not None
    assert "+1 auto-flush" in finding.sentence


def test_orm_entity_counts_stay_unknown_when_any_orm_evidence_is_unmeasured(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence(
        "cache",
        {"operation": "MISS"},
        ("orm", {"entitiesInContext": -1}),
        {"entitiesInContext": 3},
        baseline_source="orm",
    )
    assert finding is not None
    assert "Peak entities in context" not in [row[0] for row in finding.rows]


def test_orm_flushes_without_auto_flushes_are_reported(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence("orm", {"flushes": 1, "partialFlushes": 0})
    assert finding is not None
    assert "+1 ORM flush" in finding.sentence


def test_orm_entity_counts_below_baseline_are_rows_but_not_highlights(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence(
        "orm",
        {"flushes": 1, "entitiesInContext": 7},
        ("cache", {"operation": "MISS"}),
        {"flushes": 1, "entitiesInContext": 8},
    )
    assert finding is not None
    assert [row for row in finding.rows if row[0] == "Peak entities in context"] == [
        ["Peak entities in context", "7", "8", "-1"]
    ]


def test_sql_execution_without_a_statement_still_proves_the_call(monkeypatch: Any) -> None:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence("sql", {"provenance": "EXECUTION", "durationNanos": 15_000_000, "sql": ""})
    assert finding is not None
    assert "+1 SQL execution (+15 ms)" in finding.sentence


# ported: RouteLatencyOutliersTests.comparesRouteSlowestOutlierAgainstClosestWarm2xxBaselineAndExcludesColdFirstRequest
def test_route_latency_outliers_uses_warm_median_threshold_and_excludes_first_request() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)  # the slow first retained request is cold, never an outlier
        warm_ids = [run.request(ORDERS, 15, (2, 1)) for _ in range(5)]
        outlier = run.request(ORDERS, 115, (2, 1), (4, 1), (6, 1))
        row = _row(run)
        assert row is not None
        assert row["status"] == "OBSERVED"
        assert row["subject"] == ORDERS
        assert row["exemplarRequestIds"] == [outlier, warm_ids[-1]]
        assert "+2 SQL executions" in row["sentence"]
        rows = run.cells(row)
        assert [cells[0] for cells in rows] == [
            "Request",
            "Duration (ms)",
            "SQL executions",
            "Distinguishing SQL",
            "Unattributed gap (ms)",
        ]
        assert rows[-2][1] == "select ?"
    finally:
        run.close()


def test_route_latency_outliers_uses_four_times_the_warm_median() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)
        for _ in range(5):
            run.request(ORDERS, 150, (2, 1))
        run.request(ORDERS, 600, (2, 1), (4, 1), (6, 1))
        row = _row(run)
        assert row is not None
        assert "warm median 150 ms" in row["sentence"]
        assert "+2 SQL executions" in row["sentence"]
    finally:
        run.close()


def test_route_latency_outliers_reports_preliminary_evidence_before_five_warm_requests() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)
        run.request(ORDERS, 15, (2, 1))
        run.request(ORDERS, 240, (2, 1), (4, 1))
        row = _row(run)
        assert row is not None
        assert row["status"] == "INSUFFICIENT"
        assert "comparing against a warm baseline needs 5" in row["sentence"]
    finally:
        run.close()


def test_route_latency_outliers_requires_a_child_work_difference() -> None:
    run = Run()
    try:
        run.request(ORDERS, 15)
        for _ in range(5):
            run.request(ORDERS, 15)
        run.request(ORDERS, 115)
        assert _row(run) is None
    finally:
        run.close()


def test_route_latency_outliers_groups_case_insensitive_sql_shapes() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)
        for _ in range(5):
            run.request(ORDERS, 15, (2, 1), text="select 1")
        run.request(ORDERS, 115, (2, 1), text="SELECT 1")
        assert _row(run) is None
    finally:
        run.close()


def test_route_latency_outliers_optional_sources_can_be_unavailable() -> None:
    run = Run(("http",))
    try:
        run.request(ORDERS, 15)
        for _ in range(5):
            run.request(ORDERS, 15)
        run.request(ORDERS, 240)
        assert _row(run) is None
        check = next(c for c in run.report()["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
    finally:
        run.close()


def test_route_latency_outliers_output_uses_the_masked_route() -> None:
    run = Run()
    try:
        canary = secrets.token_hex(16)
        run.request(ORDERS, 15, path=f"/api/orders/{canary}", matched=False)
        for _ in range(5):
            run.request(ORDERS, 15, (2, 1), path=f"/api/orders/{canary}", matched=False)
        run.request(ORDERS, 240, (2, 1), (4, 1), path=f"/api/orders/{canary}", matched=False)
        report = json.dumps(run.report())
        assert canary not in report
        assert _row(run) is not None
    finally:
        run.close()


def test_route_latency_outliers_read_has_no_side_effects(no_side_effects: Any) -> None:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(no_side_effects.state_dir))
    no_side_effects.installed()
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop opens a self-pipe socket.
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)
    assert client.get(API).status_code == 200
    assert no_side_effects.violations == []


# ported: RouteLatencyOutliersTests.doesNotCompareARedirectWriteAgainstValidationError200RerendersAndCallsOutUnattributedHandlerGap  # noqa: E501
def test_does_not_compare_redirect_write_against_200_rerenders_and_calls_out_unattributed_gap() -> None:
    run = Run()
    try:
        reg = "POST /registration"
        run.request(reg, 140, status=302)
        for _ in range(5):
            run.request(reg, 6, status=200)
        run.request(reg, 128, (1, 3), (5, 2.9), status=302, text="insert into users (id, email) values (?, ?)")
        assert _row(run) is None

        cat = "GET /api/catalog/{id}"
        run.request(cat, 300, status=200)
        for _ in range(5):
            run.request(cat, 15, (1, 2), status=200, text="select * from catalog where id = ?")
        run.request(cat, 300, (1, 2), status=200, text="select * from catalog where id = ?")  # no child diff
        cat_bcrypt = run.request(cat, 220, (1, 2), (4, 6), status=200, text="select * from catalog_audit where id = ?")

        outlier = _row(run)
        assert outlier is not None
        assert outlier["subject"] == cat
        assert outlier["exemplarRequestIds"][0] == cat_bcrypt
        assert "slow request" in outlier["sentence"]
        assert "outside recorded child calls" in outlier["sentence"]
        assert len(outlier["whatToCheck"]) == 3
        assert "handler CPU work" in outlier["whatToCheck"][-1]
        assert "A wait for a pooled connection is not measured and can be part of it" in outlier["whatToCheck"][-1]
        assert any(cells[0] == "Unattributed gap (ms)" for cells in run.cells(outlier))
    finally:
        run.close()


def test_post_write_request_is_not_compared_against_non_write_200_cohort_and_3xx_uses_3xx_cohort() -> None:
    run = Run()
    try:
        submit = "POST /api/submit"
        run.request(submit, 200, status=200)
        for _ in range(5):
            run.request(submit, 5, status=200)
        run.request(submit, 150, (1, 2), status=200, text="insert into orders (id) values (?)")
        assert _row(run) is None

        redir = "GET /api/redirect"
        run.request(redir, 300, status=302)
        for _ in range(5):
            run.request(redir, 15, (1, 2), status=302, text="select * from routes where id = ?")
        run.request(redir, 200, (1, 50), (55, 50), (110, 50), status=302, text="select * from routes where id = ?")
        outlier = _row(run)
        assert outlier is not None
        assert outlier["subject"] == redir
        assert "warm 3xx requests" in outlier["sentence"]
        assert "outside recorded child calls" not in outlier["sentence"]
        assert len(outlier["whatToCheck"]) == 2
    finally:
        run.close()


def test_write_classification_does_not_parse_every_statement_again_for_each_candidate(monkeypatch: Any) -> None:
    parses: list[str] = []
    real = sql_tables._sanitize

    def counting(sql: str, *, target_lists: bool) -> tuple[str, bool]:
        parses.append(sql)
        return real(sql, target_lists=target_lists)

    monkeypatch.setattr(sql_tables, "_sanitize", counting)
    run = Run()
    try:
        for _ in range(20):
            run.request("POST /api/search", 5, *[(1, 0.1)] * 5, text="select * from orders where id = ?")
        run.request("POST /api/search", 400, *[(1, 0.1)] * 6, text="select * from orders where id = ?")
        parses.clear()
        assert _row(run) is not None
        assert len(parses) <= 1  # one distinct statement
    finally:
        run.close()


def test_a_write_to_a_quoted_table_is_not_compared_with_requests_that_wrote_nothing() -> None:
    for text in ('update "order" set total = 1', 'select 1; update "order" set total = 1'):
        run = Run()
        try:
            submit = "POST /api/submit"
            run.request(submit, 200)
            for _ in range(5):
                run.request(submit, 5)
            run.request(submit, 150, (1, 2), text=text)
            assert "update ? set total" in str(run.journal.records("sql")[0]["sql"])
            assert _row(run) is None
        finally:
            run.close()


def test_under_full_exposure_a_semicolon_in_a_literal_or_comment_never_makes_a_read_a_write() -> None:
    for text in (
        "select id from t where note = 'a; update b set c'",
        "select id from t -- a; delete from b",
        "select id from t /* a; insert into b */",
    ):
        run = Run(expose_values="FULL")
        try:
            submit = "POST /api/submit"
            run.request(submit, 200)
            for _ in range(5):
                run.request(submit, 5)
            run.request(submit, 150, (1, 2), text=text)
            stored = str(run.journal.records("sql")[0]["sql"])
            assert ";" not in stored, stored  # FULL shows literals elsewhere, never in the journal's statement
            assert _row(run) is not None, text
        finally:
            run.close()


def test_the_latency_gap_check_says_outbound_http_calls_are_not_recorded() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)
        for _ in range(5):
            run.request(ORDERS, 15, (2, 1))
        run.request(ORDERS, 240, (2, 1), (4, 1))
        row = _row(run)
        assert row is not None
        assert "HTTP client calls" not in row["whatToCheck"][-1]
        assert "outbound HTTP" in row["whatToCheck"][-1]
        assert "Outbound HTTP calls are not recorded, so their time is not compared here." in row["limitations"]
    finally:
        run.close()


def test_a_secret_looking_statement_does_not_cut_off_the_outlier_sentence() -> None:
    run = Run()
    try:
        run.request(ORDERS, 350)
        for _ in range(5):
            run.request(ORDERS, 15, (2, 1))
        run.request(ORDERS, 240, (2, 1), text="select id from users where password = 'x'")
        row = _row(run)
        assert row is not None
        assert row["sentence"].endswith("ms outside recorded child calls.")
    finally:
        run.close()


def _orm_rows(monkeypatch: Any, target: dict[str, object], base: dict[str, object]) -> tuple[Any, dict[str, list[str]]]:
    _record_optional_sources(monkeypatch)
    finding = _evaluate_child_evidence("orm", target, ("cache", {"operation": "MISS"}), base)
    assert finding is not None
    return finding, {row[0]: row[1:] for row in finding.rows}


def test_two_lower_bounds_of_the_context_size_have_no_difference(monkeypatch: Any) -> None:
    finding, rows = _orm_rows(
        monkeypatch,
        {"flushes": 1, "entitiesInContext": 8, "entitiesLowerBound": True},
        {"flushes": 1, "entitiesInContext": 3, "entitiesLowerBound": True},
    )
    assert rows["Peak entities in context"] == ["at least 8", "at least 3", "unknown"]
    assert "in context" not in finding.sentence


def test_flushes_of_unknown_origin_are_not_compared_by_kind(monkeypatch: Any) -> None:
    finding, rows = _orm_rows(
        monkeypatch, {"flushes": 0, "partialFlushes": 0, "unknownFlushes": 2}, {"flushes": 1, "partialFlushes": 0}
    )
    assert rows["ORM (flushes / auto-flushes)"] == ["unknown", "1 / 0", "unknown"]
    assert "flush" not in finding.sentence


def test_incomplete_orm_statements_leave_no_gap_to_report(monkeypatch: Any) -> None:
    known, unknown = {"statements": 1, "flushes": 1}, {"statements": None, "statementsIncomplete": True, "flushes": 1}
    with_gap, _ = _orm_rows(monkeypatch, known, known)
    assert "outside recorded child calls" in with_gap.sentence
    for target, base in ((unknown, known), (known, unknown)):
        without_gap, rows = _orm_rows(monkeypatch, target, base)
        assert "outside recorded child calls" not in without_gap.sentence
        assert "unknown" in rows["ORM (flushes / auto-flushes)"]


def test_after_a_clear_the_cleared_limitation_is_added() -> None:
    run = Run()
    try:
        run.request("GET /work", 10, (2, 1))
        run.journal.discard()
        run.requests += 4_000_000_000
        for _ in range(4):
            run.request("GET /work", 10, (2, 1))
        run.request("GET /work", 250, (2, 1), (4, 1), (6, 1))
        row = _row(run)
        assert row is not None
        assert (
            "Events were evicted or cleared, so the route's first retained request may not be its cold first "
            "request in this run." in row["limitations"]
        )
    finally:
        run.close()
