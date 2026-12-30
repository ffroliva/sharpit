"""SQL Trace recorder, normaliser and category (F3, spec §7.3). Pure: no SQLAlchemy needed.

Ported from BootUI ``SqlStatementNormalizerTests`` (every case, cited per test), ``SqlTraceRecorderTests`` (cited per
test) and ``SqlTracingProxies.categoryOf``. Dropped, with reason: ``recordsNothingWhenDisabled`` (a disabled panel or
``SQL_TRACE_ENABLED=false`` builds no recorder at all), ``recordsNothingWhenCaptureGuardSuppressed`` (the ``INTERNAL``
marker is checked by the listener, see ``test_internal_statements_not_traced``), the idle-suspension cases (no idle
reclaim in sharpit), ``tracksWrappedDataSourceNames`` (data sources are the engine registry,
``tests/engine/test_sqla.py``), the trace-id provider and span-enricher cases (the trace id is the sharpit request
id) and the ``selectCallSite`` StackWalker cases (replaced by the frame-walk cases below).
"""

from __future__ import annotations

import functools
import gc
import re
import sys
import threading
import weakref
from typing import Any

import pytest
from tests.dialect_ids import dialect_id

from sharpit.engine import sqltext
from sharpit.engine.capture import sqltrace
from sharpit.engine.capture.sqltrace import (
    ENTRY_KEYS,
    GROUP_KEYS,
    REPORT_KEYS,
    STATS_KEYS,
    SqlTraceRecorder,
    category_of,
    normalize,
    normalize_sql,
    unavailable_report,
)
from sharpit.engine.masking import MASK, Exposure, Masker
from sharpit.engine.sqltext import Dialect, Shape

MASKED = Masker(Exposure.MASKED, True)
WITH_PARAMETERS = Masker(Exposure.MASKED, True, capture_parameters=True)
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJyZXNldCJ9.c2lnbmF0dXJlLWJ5dGVz"


def _recorder(masker: Masker = MASKED, **kw: Any) -> SqlTraceRecorder:
    return SqlTraceRecorder(masker, **kw)


def _record(recorder: SqlTraceRecorder, sql: str = "select 1", **kw: Any) -> None:
    fields: dict[str, Any] = {
        "duration_ns": 1_000_000,
        "thread": "main",
        "connection_id": "c1",
        "dialect": Dialect.POSTGRESQL,
        **kw,
    }
    recorder.record(sql, **fields)


def _entries(recorder: SqlTraceRecorder) -> list[dict[str, Any]]:
    return recorder.report([])["entries"]


# --- SqlStatementNormalizer ------------------------------------------------------------------------------------------


def _fingerprint(sql: str) -> str:
    return normalize(sql, Dialect.POSTGRESQL).fingerprint


def test_replaces_string_and_numeric_literals():
    # ported: SqlStatementNormalizerTests.replacesStringAndNumericLiteralsSoEquivalentExecutionsAggregate
    first = _fingerprint("select * from users where id = 41 and name = 'ada'")
    second = _fingerprint("select * from users where id = 42 and name = 'grace'")
    assert first == second == "select * from users where id = ? and name = ?"


def test_never_leaves_a_literal_value():
    # ported: SqlStatementNormalizerTests.neverLeavesALiteralValueInTheNormalizedText
    result = normalize(
        "insert into audit (actor, token) values ('ada@example.com', 'sk-live-9f3b')", Dialect.POSTGRESQL
    )
    assert "ada@example.com" not in result.sql
    assert "sk-live-9f3b" not in result.sql
    assert result.literal_count == 2


def test_folds_in_lists():
    # ported: SqlStatementNormalizerTests.foldsInListsSoListLengthDoesNotSplitOneStatementIntoMany
    three = _fingerprint("select * from t where id in (1, 2, 3)")
    thirty = _fingerprint("select * from t where id in (1,2,3,4,5,6,7,8,9,10)")
    assert three == thirty == "select * from t where id in (?)"


def test_case_insensitive_fingerprint_keeps_text_as_written():
    # ported: SqlStatementNormalizerTests.isCaseInsensitiveForGroupingButKeepsTheStatementAsWritten
    upper, lower = (
        normalize("SELECT ID FROM USERS", Dialect.POSTGRESQL),
        normalize("select id from users", Dialect.POSTGRESQL),
    )
    assert upper.fingerprint == lower.fingerprint
    assert upper.sql == "SELECT ID FROM USERS"


def test_keeps_quoted_identifiers():
    # ported: SqlStatementNormalizerTests.keepsQuotedIdentifiersSoDifferentColumnsNeverCollapse
    assert _fingerprint('select "firstName" from "user"') != _fingerprint('select "lastName" from "user"')
    assert '"firstName"' in normalize_sql('select "firstName" from "user"', Dialect.POSTGRESQL)


def test_digits_inside_identifiers_are_not_literals():
    # ported: SqlStatementNormalizerTests.doesNotTreatDigitsInsideIdentifiersAsLiterals
    result = normalize("select t2.column1 from order_2024 t2 where t2.column1 = 7", Dialect.POSTGRESQL)
    assert result.sql == "select t2.column1 from order_2024 t2 where t2.column1 = ?"
    assert result.literal_count == 1


def test_collapses_whitespace_and_strips_comments():
    # ported: SqlStatementNormalizerTests.collapsesWhitespaceAndStripsComments
    result = normalize(
        "select id\n  from users -- the comment\n  where id = 1 /* inline */ and active = true", Dialect.POSTGRESQL
    )
    assert result.sql == "select id from users where id = ? and active = ?"


@pytest.mark.parametrize(
    ("sql", "count"),
    [
        ("select * from t where id = 42", 1),
        ("select * from t where id in (1, 2)", 2),
        ("select * from t where name like 'a%'", 1),
        ("select * from t where age >= 18", 1),
        ("select 1, 'literal' from dual", 0),
        ("select * from t limit 50 offset 100", 0),
        ("select cast(x as decimal(10, 2)) from t", 0),
    ],
)
def test_predicate_literal_count(sql: str, count: int):
    # ported: SqlStatementNormalizerTests.countsLiteralsInPredicatePositionsSeparately,
    # doesNotCountProjectedOrPagingLiteralsAsPredicateLiterals
    assert normalize(sql, Dialect.POSTGRESQL).predicate_literal_count == count


def test_survives_unterminated_quotes():
    # ported: SqlStatementNormalizerTests.survivesUnterminatedQuotesFromTruncatedCapture
    assert normalize_sql("select * from t where name = 'ad", Dialect.POSTGRESQL) == "select * from t where name = ?"


def test_doubled_quote_escape():
    # ported: SqlStatementNormalizerTests.handlesDoubledQuoteEscapesWithoutSplittingTheLiteral
    result = normalize("select * from t where name = 'it''s' and id = 1", Dialect.POSTGRESQL)
    assert result.sql == "select * from t where name = ? and id = ?"
    assert result.literal_count == 2


def test_bounds_the_scan():
    # ported: SqlStatementNormalizerTests.boundsTheScanSoAPathologicalStatementCannotDominate
    assert len(normalize_sql("select * from t where x in (" + "1," * 30_000 + "1)", Dialect.POSTGRESQL)) < 1000


def test_masks_dollar_quoted_strings():
    # ported: SqlStatementNormalizerTests.masksPostgresDollarQuotedStrings
    result = normalize("select * from t where note = $$top secret$$ and tag = $x$vip$x$", Dialect.POSTGRESQL)
    assert result.sql == "select * from t where note = ? and tag = ?"
    assert result.predicate_literal_count == 2


def test_unterminated_dollar_run_left_alone():
    # ported: SqlStatementNormalizerTests.leavesAnUnterminatedDollarRunAloneRatherThanSwallowingTheStatement
    assert normalize_sql("select a$b$c from t where id = 5", Dialect.MYSQL_FAMILY) == "select a$b$c from t where id = ?"


def test_double_quoted_run_that_cannot_be_an_identifier():
    # ported: SqlStatementNormalizerTests.masksADoubleQuotedRunThatCannotBeAnIdentifier
    assert (
        normalize_sql('select * from t where name = "Ada Lovelace"', Dialect.POSTGRESQL)
        == "select * from t where name = ?"
    )
    assert (
        normalize_sql('select "firstName" from t where id = 1', Dialect.POSTGRESQL)
        == 'select "firstName" from t where id = ?'
    )


STRIPE_LIKE = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"


def test_double_quoted_value_right_of_a_comparison_is_a_literal():
    # MySQL reads "bob" as a string; an identifier-shaped value in a value position is a literal, fail closed
    assert normalize_sql('select * from t where name = "bob"', Dialect.POSTGRESQL) == "select * from t where name = ?"


def test_double_quoted_values_in_an_in_list_are_literals():
    assert (
        normalize_sql('select * from t where name in ("ann", "bob")', Dialect.POSTGRESQL)
        == "select * from t where name in (?)"
    )


def test_double_quoted_values_in_a_values_list_are_literals():
    sql = 'insert into t ("a", "b") values ("ann", "bob"), ("cy", "di")'
    assert normalize_sql(sql, Dialect.POSTGRESQL) == 'insert into t ("a", "b") values (?, ?), (?, ?)'


def test_double_quoted_like_pattern_is_a_literal():
    assert (
        normalize_sql('select * from t where name like "bob"', Dialect.POSTGRESQL)
        == "select * from t where name like ?"
    )


def test_double_quoted_secret_is_a_literal_anywhere():
    assert STRIPE_LIKE not in normalize_sql(f'select "{STRIPE_LIKE}" as k from t', Dialect.POSTGRESQL)


def test_double_quoted_identifiers_stay_readable():
    sql = """select "userId" from "Order" where "status" = 'x'"""
    assert normalize_sql(sql, Dialect.POSTGRESQL) == 'select "userId" from "Order" where "status" = ?'


def test_qualified_double_quoted_identifier_in_a_join_stays_readable():
    sql = 'select * from "a" join "b" on "a"."id" = "b"."id"'
    assert normalize_sql(sql, Dialect.POSTGRESQL) == sql


def test_boolean_literals_aggregate():
    # ported: SqlStatementNormalizerTests.normalizesBooleanLiteralsSoEquivalentPredicatesAggregate
    assert _fingerprint("select * from t where active = true") == _fingerprint("select * from t where active = FALSE")


def test_collapses_in_lists_but_not_projections():
    # ported: SqlStatementNormalizerTests.collapsesInListsButNotProjectionsOrArguments
    assert (
        normalize_sql("select * from t where id in (1, 2, 3)", Dialect.POSTGRESQL) == "select * from t where id in (?)"
    )
    assert _fingerprint("select 1, 2 from dual") != _fingerprint("select 1 from dual")
    assert (
        normalize_sql("insert into t (a, b) values (1, 2)", Dialect.POSTGRESQL) == "insert into t (a, b) values (?, ?)"
    )


def test_empty_result_for_blank_sql():
    # ported: SqlStatementNormalizerTests.returnsAnEmptyResultForNullOrBlankSql
    assert normalize("   ", Dialect.POSTGRESQL).fingerprint == ""
    assert normalize("", Dialect.POSTGRESQL).sql == ""


def test_escape_string_literal():
    # derived: spec §7.3 names PostgreSQL E'...' strings; the backslash escape keeps the quote inside the literal
    assert "hunter2" not in normalize_sql(r"select * from u where p = E'hunter2\'s'", Dialect.POSTGRESQL)


# --- SqlTracingProxies.categoryOf ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "category"),
    [
        *((f"{k} x", "SELECT") for k in ("SELECT", "WITH", "SHOW", "VALUES", "TABLE")),
        ("insert into t values (1)", "INSERT"),
        *((f"{k} x", "UPDATE") for k in ("UPDATE", "MERGE", "UPSERT")),
        ("delete from account", "DELETE"),
        *((f"{k} x", "DDL") for k in ("CREATE", "ALTER", "DROP", "TRUNCATE", "COMMENT", "RENAME", "GRANT", "REVOKE")),
        ("/* hint */ SELECT 1", "SELECT"),
        ("-- note\n  ((select 1))", "SELECT"),
        ("PRAGMA foreign_keys", "OTHER"),
        ("", "OTHER"),
    ],
)
def test_category_of_table(sql: str, category: str):
    # ported: SqlTracingProxies.categoryOf / firstKeyword (verbatim), SqlTracingProxiesTests category assertions
    assert category_of(sql) == category


# --- SqlTraceRecorder ------------------------------------------------------------------------------------------------


def test_evicts_oldest_and_counts_evictions():
    # ported: SqlTraceRecorderTests.evictsOldestBeyondCapacityAndCountsEvictions
    recorder = _recorder(max_entries=2)
    for sql in ("select first", "select second", "select third"):
        _record(recorder, sql)
    report = recorder.report([])
    assert [e["sql"] for e in report["entries"]] == ["select third", "select second"]
    assert (report["totalCaptured"], report["stats"]["evicted"]) == (3, 1)
    assert "Older queries were dropped; the buffer keeps up to 2 executions, newest first." in report["warnings"]


def test_sqlite_without_an_identity_key_explains_missing_group_identities() -> None:
    recorder = _recorder(Masker(Exposure.MASKED, True))
    _record(recorder, "select * from users", dialect=Dialect.SQLITE)

    assert (
        "SQLite statement identities are unavailable because sharpit could not load a state key"
        in recorder.report([])["warnings"]
    )


def test_drops_parameters_when_capture_disabled():
    # ported: SqlTraceRecorderTests.dropsParametersWhenCaptureDisabled
    recorder = _recorder()
    _record(recorder, "select ?", parameters=("x",))
    entry = _entries(recorder)[0]
    assert entry["parameters"] == []
    assert entry["statementType"] == "PREPARED"


def test_keeps_parameters_and_thread_when_capture_enabled():
    # ported: SqlTraceRecorderTests.keepsParametersAndThreadWhenCaptureEnabled
    recorder = _recorder(WITH_PARAMETERS)
    _record(recorder, "select ?", parameters=("x",), thread="worker-1")
    entry = _entries(recorder)[0]
    assert (entry["parameters"], entry["thread"]) == (["'x'"], "worker-1")


def test_flags_slow_queries_by_threshold():
    # ported: SqlTraceRecorderTests.flagsSlowQueriesByThreshold, slowFlaggingDisabledWhenThresholdZero
    recorder = _recorder(slow_query_threshold_millis=100)
    _record(recorder, duration_ns=150_000_000)
    _record(recorder, duration_ns=50_000_000)
    assert [e["slow"] for e in _entries(recorder)] == [False, True]
    off = _recorder(slow_query_threshold_millis=0)
    _record(off, duration_ns=5_000_000_000)
    assert _entries(off)[0]["slow"] is False


@pytest.mark.parametrize(
    ("rowcount", "shown"),
    [(3, 3), (0, 0), (2**63 - 1, None), (2**64 - 1, None), (-1, None)],
    ids=["exact", "none", "signed-sentinel", "unbuffered-pymysql", "unknown"],
)
def test_affected_rows_never_shows_a_driver_sentinel(rowcount: int, shown: int | None):
    """PyMySQL's unbuffered cursor sets ``rowcount`` to 18446744073709551615 before its rows are read."""
    recorder = _recorder()
    _record(recorder, "select", rowcount=rowcount)
    assert _entries(recorder)[0]["affectedRows"] == shown


def test_computes_aggregate_stats():
    # ported: SqlTraceRecorderTests.computesAggregateStats
    recorder = _recorder()
    _record(recorder, "select", duration_ns=10_000_000)
    _record(recorder, "update", parameters=(1,), duration_ns=200_000_000, rowcount=3)
    _record(recorder, "insert", parameters=[(1,)] * 5, executemany=True, duration_ns=50_000_000, success=False,
            error=RuntimeError("boom"))  # fmt: skip
    stats = recorder.report([])["stats"]
    assert stats == {
        "totalQueries": 3,
        "totalDurationMillis": 260,
        "maxDurationMillis": 200,
        "avgDurationMillis": 260 / 3,
        "slowQueries": 1,
        "failedQueries": 1,
        "batchExecutions": 1,
        "selectCount": 1,
        "insertCount": 1,
        "updateCount": 1,
        "deleteCount": 0,
        "otherCount": 0,
        "evicted": 0,
    }


def test_groups_repeated_selects_and_flags_n_plus_one():
    # ported: SqlTraceRecorderTests.groupsRepeatedSelectsAndFlagsNPlusOne (grouped on the normalised statement)
    recorder = _recorder(n_plus_one_threshold=5)
    for parent in range(6):
        _record(recorder, f"select * from child where parent_id = {parent}")
    _record(recorder, "select * from parent")
    _record(recorder, "update parent set x = ?", parameters=(1,))
    groups = recorder.report([])["topStatements"]
    assert len(groups) == 3
    top = groups[0]
    assert (top["sql"], top["executions"], top["potentialNPlusOne"], top["callSites"]) == (
        "select * from child where parent_id = ?", 6, True, []
    )  # fmt: skip
    assert [g["potentialNPlusOne"] for g in groups].count(True) == 1


def test_n_plus_one_needs_a_select_at_threshold():
    # derived: spec §7.3, potentialNPlusOne is a SELECT group with >= N_PLUS_ONE_THRESHOLD executions
    recorder = _recorder(n_plus_one_threshold=3)
    for _ in range(2):
        _record(recorder, "select * from a where id = 1")
    for _ in range(3):
        _record(recorder, "delete from b where id = 1")
    assert not any(g["potentialNPlusOne"] for g in recorder.report([])["topStatements"])
    _record(recorder, "select * from a where id = 2")
    groups = recorder.report([])["topStatements"]  # tie on 3 executions: ordered by sql
    assert [(g["category"], g["potentialNPlusOne"]) for g in groups] == [("DELETE", False), ("SELECT", True)]


def test_clear_empties_buffer_but_keeps_total():
    # ported: SqlTraceRecorderTests.clearEmptiesBufferButKeepsTotalCaptured
    recorder = _recorder()
    _record(recorder)
    recorder.clear()
    report = recorder.report([])
    assert (report["entries"], report["topStatements"], report["totalCaptured"]) == ([], [], 1)


def test_clear_evicts_raw_statements_from_recorder_cache():
    recorder = _recorder()
    other = _recorder()
    raw = "SELECT * FROM users WHERE email = 'raw-cache-sentinel@example.com'"
    _record(recorder, raw)
    _record(other, raw)
    assert recorder._statement_output.cache_info().currsize > 0  # pyright: ignore[reportPrivateUsage]
    recorder.clear()
    assert recorder._statement_output.cache_info().currsize == 0  # pyright: ignore[reportPrivateUsage]
    assert other._statement_output.cache_info().currsize > 0  # pyright: ignore[reportPrivateUsage]


class _Statement(str):
    """A statement that can be watched: ``str`` itself takes no weak reference."""


def test_no_raw_statement_stays_in_memory_after_a_clear():
    raw = _Statement("SELECT * FROM users WHERE email = 'raw-memory-sentinel@example.com'")
    held = weakref.ref(raw)
    recorder = _recorder()
    _record(recorder, raw)
    category_of(raw)  # as the journal and the test-session sink ask, beside the recorder
    del raw
    gc.collect()
    assert held() is not None  # the control: the recorder keeps it until the clear
    recorder.clear()
    gc.collect()
    assert held() is None


def test_signals_on_record_clear_and_recording_change(monkeypatch: pytest.MonkeyPatch):
    # ported: SqlTraceRecorderTests.notifiesSubscribersOnRecordClearAndRecordingChange
    recorder = _recorder()
    ticks: list[int] = []
    monkeypatch.setattr(recorder.changes, "signal", lambda: ticks.append(1))
    _record(recorder)
    recorder.clear()
    recorder.set_recording(False)
    recorder.set_recording(False)  # no change, no tick
    assert len(ticks) == 3


def test_paused_records_nothing():
    # ported: SqlTraceRecorderTests.recordsNothingWhenPaused
    recorder = _recorder(recording=False)
    _record(recorder)
    report = recorder.report([])
    assert (report["entries"], report["capturing"]) == ([], False)
    assert "Recording is paused. Resume it to capture new queries." in report["warnings"]
    recorder.set_recording(True)
    _record(recorder)
    assert len(_entries(recorder)) == 1


def test_aggregates_capped_500_lru():
    # derived: spec §7.3, top-statement aggregates are capped at 500 keys, least recently seen evicted first
    recorder = _recorder(max_entries=10, n_plus_one_threshold=2)
    _record(recorder, "select * from kept")
    for table in range(500):
        _record(recorder, f"select * from t{table}")
        if table == 250:
            _record(recorder, "select * from kept")  # seen again: now newer than t0..t250
    assert recorder.aggregate_count == 500
    groups = {g["sql"]: g for g in recorder.report([])["topStatements"]}
    assert groups["select * from kept"]["executions"] == 2  # survived: t0 was evicted, not "kept"
    recorder2 = _recorder(max_entries=10)
    for table in range(501):
        _record(recorder2, f"select * from t{table}")
    _record(recorder2, "select * from t0")  # t0 was evicted, so it starts again at one execution
    assert recorder2.aggregate_count == 500
    assert next(g for g in recorder2.report([])["topStatements"] if g["sql"] == "select * from t0")["executions"] == 1


def test_top_statements_limit_and_order():
    # ported: SqlTraceRecorder.topStatements (executions desc, then sql, at most 20)
    recorder = _recorder(max_entries=500)
    for n in range(25):
        for _ in range(n % 3 + 1):
            _record(recorder, f"select * from t{n:02d}")
    groups = recorder.report([])["topStatements"]
    assert len(groups) == 20
    assert [(g["executions"], g["sql"]) for g in groups] == sorted(
        ((g["executions"], g["sql"]) for g in groups), key=lambda x: (-x[0], x[1])
    )


def test_concurrent_record_and_report():
    # derived: spec §7.3, sync endpoints record from several threads while a report is built
    recorder = _recorder(max_entries=50)
    stop = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                recorder.report([])
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
                errors.append(exc)

    def writer(n: int) -> None:
        for i in range(500):
            _record(recorder, f"select * from w{n} where i = {i}")

    reading = threading.Thread(target=reader)
    reading.start()
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    stop.set()
    reading.join()
    report = recorder.report([])
    assert errors == []
    assert report["totalCaptured"] == 4000
    assert report["stats"]["totalQueries"] + report["stats"]["evicted"] == 4000
    assert sum(g["executions"] for g in report["topStatements"]) == 4000  # 8 groups, all within the top 20


def test_literals_normalised_when_params_off():
    # derived: spec §7.3 masking, inline literals never reach the buffer while parameter capture is off
    statements = [
        "insert into users (name, password) values ('bob', 'hunter2')",
        "select * from notes where body = $$hunter2$$",
        r"select * from users where p = E'hunter2'",
    ]
    for masker in (MASKED, Masker(Exposure.FULL, True), Masker(Exposure.METADATA_ONLY, True, capture_parameters=True)):
        recorder = _recorder(masker)
        for sql in statements:
            _record(recorder, sql)
        assert "hunter2" not in str(recorder.report([]))
    assert _entries(recorder)[-1]["sql"] == "insert into users (name, password) values (?, ?)"


def test_raw_text_masked_when_params_on():
    # derived: spec §7.3, with parameter capture on the raw SQL goes through mask_text
    recorder = _recorder(WITH_PARAMETERS)
    _record(recorder, "update users set password = 'hunter2' where id = 4")
    entry = _entries(recorder)[0]
    assert entry["sql"] == f"update users set password = {MASK}"
    # the aggregate takes the masker pass: a sensitive key's value reads ``******`` even where it was a ``?``
    assert recorder.report([])["topStatements"][0]["sql"] == f"update users set password = {MASK} where id = ?"


def test_parameter_caps_and_masking():
    # derived: spec §7.3 bind values, at most 5 sets x 5 values, 200 chars, dict by key and value, positional by value
    recorder = _recorder(WITH_PARAMETERS, max_parameter_length=20)
    _record(recorder, "insert", parameters=[tuple(range(7))] * 8, executemany=True)
    _record(recorder, "select", parameters={"password": "hunter2", "name": "bob", "tok": JWT, "long": "x" * 50})
    _record(recorder, "select", parameters=(JWT, "plain"))
    positional, named, batch = _entries(recorder)
    assert batch["batchSize"] == 8
    assert batch["parameters"] == ["0", "1", "2", "3", "4"] * 5
    assert named["parameters"] == [f"password={MASK}", "name='bob'", f"tok={MASK}", "long='" + "x" * 19 + "…"]
    assert positional["parameters"] == [MASK, "'plain'"]
    assert positional["batchSize"] == 0


def test_metadata_only_no_parameters_even_when_capture_on():
    # derived: spec §7.3, METADATA_ONLY suppresses parameters and SQL error text even when capture is on
    recorder = _recorder(Masker(Exposure.METADATA_ONLY, True, capture_parameters=True))
    _record(recorder, "select ?", parameters=("hunter2",), success=False, error=RuntimeError("password=hunter2"))
    report = recorder.report([])
    entry = report["entries"][0]
    assert (entry["parameters"], entry["errorMessage"], report["captureParameters"]) == ([], None, False)
    assert "hunter2" not in str(report)


def test_error_message_masked_and_inline_sql_normalised():
    # derived: spec §7.3, §11: [parameters: ...] dropped, and the [SQL: ...] copy of the statement normalised
    recorder = _recorder()
    sql = "insert into u (id, p) values (1, 'hunter2')"
    error = RuntimeError(f"(sqlite3.IntegrityError) UNIQUE\n[SQL: {sql}]\n[parameters: ('{JWT}',)]")
    _record(recorder, sql, success=False, error=error)
    message = _entries(recorder)[0]["errorMessage"]
    statement = "insert into u (id, p) values (?, ?)"
    assert message == f"(sqlite3.IntegrityError) UNIQUE\n[SQL: {statement}]\n[parameters: {MASK}]"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            '(psycopg.errors.UniqueViolation) duplicate key value violates unique constraint "u_secret_key"\n'
            "DETAIL:  Key (secret)=(hunter2-xyz) already exists.",
            "(psycopg.errors.UniqueViolation) duplicate key value violates unique constraint ?",
        ),
        (
            '(psycopg.errors.InvalidTextRepresentation) invalid input syntax for type integer: "hunter2-xyz"',
            "(psycopg.errors.InvalidTextRepresentation) invalid input syntax for type integer: ?",
        ),
        (
            "(pymysql.err.IntegrityError) (1062, \"Duplicate entry 'hunter2-xyz' for key 'secret'\")",
            '(pymysql.err.IntegrityError) (1062, "Duplicate entry ?")',
        ),
    ],
)
def test_driver_message_values_dropped_with_parameters_off(message: str, expected: str):
    # derived: spec §11 every captured value masked; PostgreSQL and MySQL echo row values in their messages
    recorder = _recorder()
    sql = "insert into u (secret) values (%(secret)s)"
    error = RuntimeError(f"{message}\n[SQL: {sql}]\n[parameters: {{'secret': 'hunter2-xyz'}}]")
    # the event's proof: since Task 28 the pymysql text no longer gives the family
    proof = Dialect.MYSQL_FAMILY if message.startswith("(pymysql.") else Dialect.POSTGRESQL
    _record(recorder, sql, success=False, error=error, dialect=proof)
    stored = _entries(recorder)[0]["errorMessage"]
    assert "hunter2" not in stored
    assert stored == f"{expected}\n[SQL: {sql}]\n[parameters: {MASK}]"


def test_sql_cut_at_max_length():
    # ported: SqlTraceRecorder.truncate (strip, cut, ellipsis)
    recorder = _recorder(max_sql_length=20)
    _record(recorder, "  select abcdefghijklmnopqrstuvwxyz from t  ")
    assert _entries(recorder)[0]["sql"] == "select abcdefghijklm…"


def test_unavailable_report_and_keys():
    # ported: SqlTraceReport.unavailable, SqlTraceStatsDto.empty
    report = unavailable_report("why")
    assert tuple(report) == REPORT_KEYS
    assert (report["available"], report["unavailableReason"], report["entries"]) == (False, "why", [])
    assert tuple(report["stats"]) == STATS_KEYS
    assert set(report["stats"].values()) == {0}


def test_entry_and_group_keys():
    # ported: SqlTraceEntryDto, SqlTraceGroupDto record components
    recorder = _recorder()
    _record(recorder, request_id="r1", call_site="app:f:3")
    report = recorder.report(["sqlite+pysqlite:///"])
    assert tuple(report["entries"][0]) == ENTRY_KEYS
    assert tuple(report["topStatements"][0]) == GROUP_KEYS
    entry = report["entries"][0]
    assert (entry["traceId"], entry["callSite"], entry["connectionId"]) == ("r1", "app:f:3", "c1")
    assert report["dataSources"] == ["sqlite+pysqlite:///"]


def test_call_site_off_ignores_given_call_site():
    # ported: SqlTraceRecorderTests.omitsCallSiteWhenCaptureDisabled
    recorder = _recorder(capture_call_site=False)
    _record(recorder, call_site="app:f:3")
    assert _entries(recorder)[0]["callSite"] is None


def test_recorder_sql_takes_the_masker_pass():
    # derived: 2026-11-05 design section 10 step 1, a secret in code position is no literal, so the scan keeps it
    token = "ghp_" + "a1B2" * 9
    recorder = _recorder()
    _record(recorder, f"SELECT * FROM t WHERE u = 'x' AND note = https://h/?token={token}")
    assert token not in _entries(recorder)[0]["sql"]
    assert token not in recorder.report([])["topStatements"][0]["sql"]
    assert token not in recorder.rows()[0]["shape"].text


def test_recorder_under_metadata_only_keeps_its_text():
    # derived: pinned on the commit before the masker pass, which must change nothing here
    recorder = _recorder(Masker(Exposure.METADATA_ONLY, True))
    _record(recorder, "SELECT * FROM users WHERE name = 'bob' AND id IN (1, 2)")
    assert _entries(recorder)[0]["sql"] == "SELECT * FROM users WHERE name = ? AND id IN (?)"
    assert recorder.report([])["topStatements"][0]["sql"] == "SELECT * FROM users WHERE name = ? AND id IN (?)"
    assert recorder.rows()[0]["shape"] == sqltext.statement_shape(
        Masker(Exposure.METADATA_ONLY, True),
        "SELECT * FROM users WHERE name = 'bob' AND id IN (1, 2)",
        Dialect.POSTGRESQL,
    )


def test_with_parameters_the_stored_text_stays_the_masked_raw_text():
    # derived: Task 3 changes the shape; with capture on the ring keeps ``mask_text(sql)``, as before it
    recorder = _recorder(WITH_PARAMETERS)
    _record(recorder, "select * from t where name = 'bob'")
    assert recorder.rows()[0]["sql"] == "select * from t where name = 'bob'"
    assert recorder.rows()[0]["shape"].text == "select * from t where name = ?"


def test_a_repeated_statement_is_masked_once(monkeypatch: pytest.MonkeyPatch):
    # derived: plan risk "125 us uncached": the pass runs per distinct statement, per recorder
    calls: list[str] = []
    real = sqltext.statement_shape

    def counted(masker: Masker, sql: str, dialect: Dialect) -> Shape:
        calls.append(sql)
        return real(masker, sql, dialect)

    monkeypatch.setattr(sqltext, "statement_shape", counted)
    first, second = _recorder(), _recorder()
    for recorder in (first, first, second):
        _record(recorder, "select 1")
    assert calls == ["select 1", "select 1"]


def test_a_shape_without_a_fingerprint_is_not_aggregated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqltext, "statement_shape", lambda _, __, dialect: Shape("SELECT ?", None, dialect, 1, 0))
    recorder = _recorder()

    _record(recorder, "select 1")

    assert recorder.aggregate_count == 0


# --- call site (frame walk) ------------------------------------------------------------------------------------------


def _app_function() -> str | None:
    return sqltrace.call_site(sys._getframe())  # noqa: SLF001


def test_call_site_is_first_application_frame():
    # derived: spec §7.3, the first application frame as module:function:line
    site = _app_function()
    assert site is not None, site
    assert re.fullmatch(r"test_sqltrace:_app_function:\d+", site), site


@pytest.mark.needs_sqlalchemy
def test_call_site_follows_greenlet_parent():
    # derived: spec §7.3, an AsyncSession listener runs in a greenlet with only SQLAlchemy frames
    greenlet = pytest.importorskip("greenlet")
    site = greenlet.greenlet(functools.partial(sqltrace.call_site, None)).switch()
    assert site is not None
    assert re.fullmatch(r"test_sqltrace:test_call_site_follows_greenlet_parent:\d+", site)


@pytest.mark.needs_sqlalchemy
def test_call_site_without_greenlet(monkeypatch: pytest.MonkeyPatch):
    # derived: spec §7.3, greenlet absent from sys.modules: only the plain stack is walked
    greenlet = pytest.importorskip("greenlet")
    child = greenlet.greenlet(functools.partial(sqltrace.call_site, None))
    monkeypatch.delitem(sys.modules, "greenlet")
    assert child.switch() is None


def test_call_site_walk_is_bounded():
    # derived: spec §7.3, at most 64 frames are walked
    here = sys._getframe()  # noqa: SLF001
    assert sqltrace.call_site(_library_frames(63, here)) is not None  # the app frame is the 64th
    assert sqltrace.call_site(_library_frames(64, here)) is None


def _library_frames(count: int, tail: object) -> Any:
    frame = tail
    for _ in range(count):
        frame = _Library(frame)
    return frame


class _Library:
    """A fake frame from an installed package (SQLAlchemy's own frames sit above the app's)."""

    f_code = type("Code", (), {"co_filename": "/venv/lib/site-packages/sqlalchemy/engine/base.py", "co_name": "x"})()
    f_globals = {"__name__": "sqlalchemy.engine.base"}
    f_lineno = 1

    def __init__(self, back: object) -> None:
        self.f_back = back


def test_sql_trace_entry_includes_duration_micros_and_report_retention():
    # ported: SqlTraceStoreTests.recordsDurationMicrosAndRetention (BootUI 2.2.0 SqlTraceEntryDto, CaptureRetentionDto)
    recorder = _recorder(max_entries=2)
    for _ in range(3):
        _record(recorder, duration_ns=1_234_567)
    report = recorder.report([])
    entry = report["entries"][0]
    assert entry.get("durationMicros") == 1_234, "durationMicros is the exact nanosecond timing, truncated"
    assert entry["durationMillis"] == 1
    assert report.get("retention") == {
        "applicationManaged": False,
        "capacity": 2,
        "reservedCapacity": 0,
        "retained": 2,
        "reserved": 0,
        "evicted": 1,
        "slowThresholdMillis": 100,
    }
    assert sqltrace.unavailable_report("off").get("retention", "missing") is None, "unavailable: retention is null"


# derived: release council probe p8_pg.py: ``[`` opened an identifier, so what sat inside it was never scanned
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT ARRAY['hunter2']", "SELECT ARRAY[?]"),
        ("SELECT * FROM t WHERE a = ANY(ARRAY['hunter2','x'])", "SELECT * FROM t WHERE a = ANY(ARRAY[?,?])"),
        ("SELECT ARRAY [ 'hunter2' ]", "SELECT ARRAY [ ? ]"),
        ("SELECT [ 'hunter2' ]", "SELECT [ ? ]"),
        ("SELECT ARRAY[1234, 5678]", "SELECT ARRAY[?, ?]"),
        ("SELECT ARRAY [1234]", "SELECT ARRAY [?]"),
        ("SELECT doc['hunter2'] FROM t", "SELECT doc[?] FROM t"),
        ("SELECT items[3] FROM t", "SELECT items[?] FROM t"),
    ],
)
@pytest.mark.parametrize("dialect", [Dialect.POSTGRESQL, Dialect.MYSQL_FAMILY], ids=dialect_id)
def test_literals_inside_brackets_are_normalised(sql: str, expected: str, dialect: Dialect) -> None:
    assert normalize(sql, dialect).sql == expected


# derived: Task 29 re-reads the generic row on PostgreSQL and the MySQL family; an open literal hides the rest on both
@pytest.mark.parametrize("dialect", [Dialect.POSTGRESQL, Dialect.MYSQL_FAMILY], ids=dialect_id)
def test_an_open_literal_in_brackets_hides_the_rest(dialect: Dialect) -> None:
    assert "hunter2" not in normalize("SELECT ARRAY['hunter2", dialect).sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT [col name] FROM t",
        "SELECT t.[col name] FROM [my table] t",
        "SELECT ([a b]) FROM t",
        "SELECT [col1] FROM t",
    ],
)
def test_bracket_identifiers_stay_verbatim(sql: str) -> None:
    assert normalize(sql, Dialect.POSTGRESQL).sql == sql


def test_a_long_run_of_open_brackets_stays_linear() -> None:
    assert normalize("[a" * 10_000, Dialect.POSTGRESQL).sql == "[a" * 10_000


# derived: a qualified bracket identifier is no subscript; (r7) a word led by a digit is read inside there too, NB4
def test_a_qualified_bracket_identifier_reads_a_word_led_by_a_digit_inside() -> None:
    assert normalize("SELECT t.[col 1] FROM t", Dialect.POSTGRESQL).sql == "SELECT t.[col ?] FROM t"


# a name of SQLite's: read as a subscript, it would give ``t.[? x]``
def test_a_qualified_bracket_identifier_is_no_subscript() -> None:
    assert normalize("SELECT t.[true x] FROM t", Dialect.MYSQL_FAMILY).sql == "SELECT t.[true x] FROM t"


# derived: release council probe p3_sql.py: the bracket identifier admitted ``$ ( / - *`` and the subscript check
# missed ``)``, ``]`` and a space, so a value inside the bracket was never scanned
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT ARRAY [lower($$hunter2$$)]", "SELECT ARRAY [lower(?)]"),
        ("SELECT ARRAY [lower($tag$hunter2$tag$)]", "SELECT ARRAY [lower(?)]"),
        ("SELECT (ARRAY[1])[lower($$hunter2$$)]", "SELECT (ARRAY[?])[lower(?)]"),
        ("SELECT a[1][md5($$hunter2$$)]", "SELECT a[?][md5(?)]"),
        ("SELECT ARRAY [abs(4111111111111111)]", "SELECT ARRAY [abs(?)]"),
        ("SELECT ARRAY [x /* password hunter2 */]", "SELECT ARRAY [x ]"),
        ("SELECT (ARRAY[TRUE])[TRUE]", "SELECT (ARRAY[?])[?]"),
        ("SELECT a[1][TRUE]", "SELECT a[?][?]"),
        ("SELECT ARRAY [TRUE]", "SELECT ARRAY [?]"),
        ("SELECT ARRAY [NOT 4111111111111111]", "SELECT ARRAY [NOT ?]"),
    ],
)
def test_a_value_inside_brackets_is_scanned(sql: str, expected: str) -> None:
    assert normalize(sql, Dialect.POSTGRESQL).sql == expected


# decided: a digit opens no name in brackets, so ``[2024 sales]`` is read as a value: readable less, leaks nothing
def test_a_bracket_starting_with_a_digit_is_a_value() -> None:
    assert normalize("SELECT [2024 sales] FROM t", Dialect.POSTGRESQL).sql == "SELECT [? sales] FROM t"


# derived: delete-the-control on the identifier body: only the subscript check was proved, here no subscript helps
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT [lower($$hunter2$$)]", "SELECT [lower(?)]"),
        ("SELECT [abs(4111111111111111)]", "SELECT [abs(?)]"),
        ("SELECT [x /* password hunter2 */]", "SELECT [x ]"),
    ],
)
def test_a_bracket_that_holds_more_than_a_name_is_scanned_anywhere(sql: str, expected: str) -> None:
    assert normalize(sql, Dialect.POSTGRESQL).sql == expected
