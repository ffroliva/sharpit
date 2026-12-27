"""DB-RUNTIME-001 over a seeded SQL Trace window (plan A-dbadv-2 Task 2)."""

from __future__ import annotations

from typing import Any

from sharpit.engine import sqltext
from sharpit.engine.collectors.database_advisor import rules_runtime
from sharpit.engine.collectors.database_advisor.catalog import Outcome, Source
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect


def _raw(*statements: str) -> list[dict[str, Any]]:
    """Ring rows as SqlTraceRecorder keeps them when parameters are captured: the raw text and its shape."""
    masker = Masker(Exposure.MASKED, True, capture_parameters=True)
    return [{"sql": sql, "shape": sqltext.statement_shape(masker, sql, Dialect.POSTGRESQL)} for sql in statements]


def _normalized(*statements: str) -> list[dict[str, Any]]:
    """Ring rows as SqlTraceRecorder keeps them by default: the literals already replaced."""
    masker = Masker(Exposure.MASKED, True)
    rows = []
    for sql in statements:
        shape = sqltext.statement_shape(masker, sql, Dialect.POSTGRESQL)
        rows.append({"sql": shape.text, "shape": shape})
    return rows


def _check(rows: list[dict[str, Any]] | None, left_out: str | None = None) -> Outcome:
    catalog: dict[str, Any] = {"tables": []}
    if rows is not None:
        catalog["runtime"] = rules_runtime.facts(rows, left_out)
    source = Source("db", "sqlite", "pysqlite", "AVAILABLE", None, catalog)
    return rules_runtime.RULES[0].check(source)


def test_runtime_001_reports_a_shape_with_text_variations() -> None:
    # ported: DatabaseAdvisorRuntimeRulesTests (distinct texts of one shape with predicate literals are one finding)
    outcome = _check(
        _raw("SELECT * FROM t WHERE id = 1", "SELECT * FROM t WHERE id = 2", "SELECT * FROM t WHERE id = 2")
    )

    assert isinstance(outcome, list)
    assert len(outcome) == 1
    assert "3 executions, 2 distinct texts" in outcome[0][1]


def test_runtime_001_never_emits_sql_text_or_literals() -> None:
    outcome = _check(_raw("SELECT * FROM u WHERE token = 's3cr3t-a'", "SELECT * FROM u WHERE token = 's3cr3t-b'"))

    assert isinstance(outcome, list)
    assert len(outcome) == 1
    assert all("s3cr3t" not in part and "token" not in part for part in outcome[0])


def test_runtime_001_placeholder_list_lengths_count_once() -> None:
    outcome = _check(
        _raw(
            "SELECT * FROM t WHERE kind = 'a' AND id IN (?, ?)", "SELECT * FROM t WHERE kind = 'a' AND id IN (?, ?, ?)"
        )
    )

    assert outcome == []


def test_runtime_001_arguments_of_a_function_ending_in_in_are_not_predicate_literals() -> None:
    assert _check(_raw("SELECT check_in(1) FROM t", "SELECT check_in(2) FROM t")) == []


def test_runtime_001_still_reports_an_in_list_beside_a_function_ending_in_in() -> None:
    outcome = _check(
        _raw("SELECT check_in(1) FROM t WHERE id IN (1)", "SELECT check_in(1) FROM t WHERE id IN (2)"),
    )

    assert isinstance(outcome, list)
    assert len(outcome) == 1


def test_runtime_001_one_text_is_not_a_variation() -> None:
    outcome = _check(_raw("SELECT * FROM t WHERE id = 1", "SELECT * FROM t WHERE id = 1"))

    assert outcome == []


def test_runtime_001_skips_an_empty_window() -> None:
    assert isinstance(_check([]), str)


def test_runtime_001_skips_when_only_normalized_text_is_kept() -> None:
    outcome = _check(_normalized("SELECT * FROM t WHERE id = 1", "SELECT * FROM t WHERE id = 2"))

    assert isinstance(outcome, str)
    assert "parameter capture" in outcome


def test_runtime_001_finds_nothing_in_statements_with_no_identity() -> None:
    rows = _raw("SELECT * FROM t WHERE id = 1", "SELECT * FROM u WHERE id = 2", "SELECT * FROM v WHERE id = 3")
    keyless = [{**row, "shape": row["shape"]._replace(fingerprint=None)} for row in rows]
    assert _check(keyless) == []


def test_runtime_001_skips_when_the_window_was_not_read() -> None:
    assert isinstance(_check(None), str)


LEFT_OUT = "Adaptive sampling kept 10 of 100 requests."


def test_runtime_001_finding_nothing_is_no_answer_once_requests_were_left_out() -> None:
    assert _check(_raw("SELECT 1 FROM t WHERE id = 1"), LEFT_OUT) == LEFT_OUT


def test_runtime_001_still_reports_a_shape_once_requests_were_left_out() -> None:
    outcome = _check(_raw("SELECT * FROM t WHERE id = 1", "SELECT * FROM t WHERE id = 2"), LEFT_OUT)
    assert isinstance(outcome, list)
    assert outcome[0][1].endswith(f"Retained window: 2 statements. {LEFT_OUT}")


def test_runtime_001_says_with_an_empty_window_that_requests_were_left_out() -> None:
    assert _check([], LEFT_OUT) == f"{rules_runtime.NOTHING_CAPTURED} {LEFT_OUT}"
