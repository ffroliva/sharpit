"""Tests for ``sharpit.engine.sqltext.row_limits`` (BootUI ``SqlRowLimitsTests``)."""

from __future__ import annotations

import pytest

from sharpit.engine.sqltext import Dialect
from sharpit.engine.sqltext import row_limits as row_limits_mod
from sharpit.engine.sqltext.lexer import _MAX_SCAN_LENGTH
from sharpit.engine.sqltext.row_limits import (
    TOK_LITERAL,
    TOK_QUOTED_IDENTIFIER,
    TOK_SYMBOL,
    TOK_WORD,
    Analysis,
    _raw_tokens,
    analyze,
)


# ported: SqlRowLimitsTests.truncatedStatementsAreIncompleteAndNeverLackAnOrderBy
def test_truncated_statements_are_incomplete_and_never_lack_an_order_by() -> None:
    analysis = analyze("select id from owner where name like ? limit ? offset ?…", Dialect.POSTGRESQL)

    assert analysis.complete is False
    assert analysis.incomplete_reason == "SQL Trace shortened the statement text."
    assert analysis.select is True
    assert analysis.row_limit is False
    assert analysis.order_by is False


# ported: SqlRowLimitsTests.statementsLongerThanTheScanLimitAreIncomplete
def test_statements_longer_than_the_scan_limit_are_incomplete() -> None:
    sql = "select id from owner where note = '" + ("x" * _MAX_SCAN_LENGTH) + "' limit ?"

    analysis = analyze(sql, Dialect.POSTGRESQL)

    assert analysis.complete is False
    assert (
        analysis.incomplete_reason == f"The statement is longer than the {_MAX_SCAN_LENGTH} characters sharpit reads."
    )
    assert analysis.select is True
    assert analysis.row_limit is False


# ported: SqlRowLimitsTests.unclosedQuotesAndCommentsAreIncomplete
def test_unclosed_quotes_and_comments_are_incomplete() -> None:
    cases = (
        (
            "select id from owner where name = 'abc limit ?",
            Dialect.POSTGRESQL,
            "A string in the statement is never closed.",
        ),
        (
            "select id from owner /* order by id limit ?",
            Dialect.POSTGRESQL,
            "A comment in the statement is never closed.",
        ),
        ('select id from owner where "name limit ?', Dialect.POSTGRESQL, "A string in the statement is never closed."),
        (
            "select $$ never closed limit ? from owner",
            Dialect.POSTGRESQL,
            "A dollar-quoted string in the statement is never closed.",
        ),
        ("select [name limit ? from owner", Dialect.SQLITE, "A quoted name in the statement is never closed."),
        ("select id from owner where note = 'a''", Dialect.POSTGRESQL, "A string in the statement is never closed."),
    )
    for sql, dialect, expected_reason in cases:
        analysis = analyze(sql, dialect)
        assert analysis.complete is False
        assert analysis.incomplete_reason == expected_reason
        mysql_analysis = analyze(sql, Dialect.MYSQL_FAMILY)
        assert mysql_analysis.complete is False
        assert mysql_analysis.incomplete_reason == expected_reason


# ported: SqlRowLimitsTests.blankAndMissingStatementsAreIncomplete
def test_blank_and_missing_statements_are_incomplete() -> None:
    missing = analyze(None, Dialect.POSTGRESQL)
    assert missing.complete is False
    assert missing.incomplete_reason == "There is no statement text."
    assert missing.select is False

    blank = analyze("   ", Dialect.POSTGRESQL)
    assert blank.complete is False
    assert blank.incomplete_reason == "There is no statement text."
    assert blank.select is False

    only_comment = analyze("-- only a comment", Dialect.POSTGRESQL)
    assert only_comment.complete is False
    assert only_comment.incomplete_reason == "There is no statement text."
    assert only_comment.select is False


# ported: SqlRowLimitsTests.aHashDirectlyAfterANameIsNotAComment
def test_a_hash_directly_after_a_name_is_not_a_comment() -> None:
    sql = "select e.emp# from emp e where e.dept# is null order by e.emp#\nlimit ?"
    for dialect in (Dialect.POSTGRESQL, Dialect.MYSQL_FAMILY, Dialect.SQLITE):
        analysis = analyze(sql, dialect)
        assert analysis.complete is False
        assert analysis.incomplete_reason == "A # in the statement is not a comment."
        assert analysis.order_by is False
        assert analysis.row_limit is False


# ported: SqlRowLimitsTests.aLeadingCommentDoesNotHideATruncatedQuery
def test_a_leading_comment_does_not_hide_a_truncated_query() -> None:
    analysis = analyze("/* generated */ select id from owner limit ? offset ?…", Dialect.POSTGRESQL)

    assert analysis.complete is False
    assert analysis.incomplete_reason == "SQL Trace shortened the statement text."
    assert analysis.select is True


# derived: token-level problem() and cut incomplete reasons across dialects
def test_token_adapter_rejects_ambiguous_comments_backslashes_and_oracle_quotes() -> None:
    cases = (
        ("select data #>> '{a}' from owner limit ?", Dialect.POSTGRESQL, "A # in the statement is not a comment."),
        ("select * from #temp limit 5", Dialect.MYSQL_FAMILY, "A # in the statement is not a comment."),
        (
            "select id from owner where note = 'a\\' limit ?",
            Dialect.POSTGRESQL,
            "A string holds a backslash, whose escape rules depend on the dialect.",
        ),
        (
            "select /*! straight_join */ id from owner limit ?",
            Dialect.MYSQL_FAMILY,
            "A MySQL or MariaDB executable comment may hold statement text.",
        ),
        (
            "select id from owner /* a /* nested */ order by id */ limit ?",
            Dialect.POSTGRESQL,
            "A comment in the statement is nested.",
        ),
        (
            "select id from t where flags # 1 = 0 order by id limit 10",
            Dialect.MYSQL_FAMILY,
            "A # in the statement may be PostgreSQL's operator rather than a MySQL comment.",
        ),
        (
            "select id from t where flags # mask = 0\n order by id\n limit 10",
            Dialect.MYSQL_FAMILY,
            "A # in the statement may be PostgreSQL's operator rather than a MySQL comment.",
        ),
        (
            'select id from t where note like "a\\" LIMIT 10 \\"b"',
            Dialect.MYSQL_FAMILY,
            "A string holds a backslash, whose escape rules depend on the dialect.",
        ),
        (
            "select id from t where note like q'[it's LIMIT 10 and it's fine]'",
            Dialect.POSTGRESQL,
            "An Oracle alternative-quoted string, whose quotes this reader does not follow.",
        ),
        (
            "select id from t /*M! ORDER BY id */ limit 10",
            Dialect.MYSQL_FAMILY,
            "A MySQL or MariaDB executable comment may hold statement text.",
        ),
        (
            "select `a\\b` from owner limit ?",
            Dialect.MYSQL_FAMILY,
            "A quoted name holds a backslash, whose escape rules depend on the dialect.",
        ),
        (
            "select id from t /*T! ORDER BY id */ limit 10",
            Dialect.MYSQL_FAMILY,
            "The statement reads differently across dialect modes.",
        ),
    )
    for sql, dialect, expected_reason in cases:
        analysis = analyze(sql, dialect)
        assert analysis.complete is False
        assert analysis.incomplete_reason == expected_reason
        assert analysis.select is True


# derived: token adapter drops comments and classifies literals, quoted identifiers, dollar quotes and Unicode
def test_token_adapter_drops_comments_and_keeps_strings_quoted_names_dollar_quotes_and_unicode() -> None:
    tokens, problem = _raw_tokens(
        "select /* c1 */ 'order by 1', \"limit\", `offset`, [fetch] from t -- c2\nlimit ?",
        Dialect.SQLITE,
    )
    assert problem is None
    assert [(t.kind, t.text) for t in tokens] == [
        (TOK_WORD, "select"),
        (TOK_LITERAL, "'order by 1'"),
        (TOK_SYMBOL, ","),
        (TOK_QUOTED_IDENTIFIER, '"limit"'),
        (TOK_SYMBOL, ","),
        (TOK_QUOTED_IDENTIFIER, "`offset`"),
        (TOK_SYMBOL, ","),
        (TOK_QUOTED_IDENTIFIER, "[fetch]"),
        (TOK_WORD, "from"),
        (TOK_WORD, "t"),
        (TOK_WORD, "limit"),
        (TOK_SYMBOL, "?"),
    ]

    mysql_tokens, mysql_problem = _raw_tokens(
        "select id from owner # prose comment\n limit ? #",
        Dialect.MYSQL_FAMILY,
    )
    assert mysql_problem is None
    assert [t.text for t in mysql_tokens] == ["select", "id", "from", "owner", "limit", "?"]

    pg_tokens, pg_problem = _raw_tokens(
        "select $body$ order by x $body$, $1 from\u2003t where a = \u20ac1",
        Dialect.POSTGRESQL,
    )
    assert pg_problem is None
    assert [(t.kind, t.text) for t in pg_tokens] == [
        (TOK_WORD, "select"),
        (TOK_LITERAL, "$body$ order by x $body$"),
        (TOK_SYMBOL, ","),
        (TOK_WORD, "$1"),
        (TOK_WORD, "from"),
        (TOK_WORD, "t"),
        (TOK_WORD, "where"),
        (TOK_WORD, "a"),
        (TOK_SYMBOL, "="),
        (TOK_WORD, "\u20ac"),
        (TOK_LITERAL, "1"),
    ]


# derived: scenario S15 (SqlRowLimits.java:125-127, safety rule 5)
def test_analyser_failure_is_unreadable_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_sql: str, _dialect: Dialect) -> tuple[list[object], str | None]:
        raise RuntimeError("boom")

    monkeypatch.setattr(row_limits_mod, "_raw_tokens", boom)

    analysis = analyze("select id from owner limit ?", Dialect.POSTGRESQL)

    assert analysis == Analysis.incomplete("The statement could not be analysed.", True)
