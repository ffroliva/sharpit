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


def _paged_without_order(sql: str, dialect: Dialect = Dialect.POSTGRESQL) -> bool:
    analysis = analyze(sql, dialect)
    return (
        analysis.complete
        and analysis.select
        and analysis.row_limit
        and not analysis.order_by
        and not analysis.set_operation
    )


# ported: SqlRowLimitsTests.postgresqlLimitAndOffsetWithoutOrderBy
def test_postgresql_limit_and_offset_without_order_by() -> None:
    analysis = analyze("select p1_0.id from owner p1_0 limit ? offset ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.incomplete_reason is None
    assert analysis.select is True
    assert analysis.row_limit is True
    assert analysis.offset is True
    assert analysis.order_by is False


# ported: SqlRowLimitsTests.postgresqlLimitAndOffsetWithOrderBy
def test_postgresql_limit_and_offset_with_order_by() -> None:
    analysis = analyze("select p1_0.id from owner p1_0 order by p1_0.id limit ? offset ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.offset is True
    assert analysis.order_by is True


# ported: SqlRowLimitsTests.mySqlLimitOffsetCountFormIsAnOffset
def test_mysql_limit_offset_count_form_is_an_offset() -> None:
    analysis = analyze("select id from owner limit ?, ?", Dialect.MYSQL_FAMILY)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.offset is True
    assert analysis.order_by is False


# ported: SqlRowLimitsTests.mySqlLiteralOffsetZeroIsTheFirstPage
def test_mysql_literal_offset_zero_is_the_first_page() -> None:
    analysis = analyze("select id from owner limit 0, 20", Dialect.MYSQL_FAMILY)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.offset is False


# ported: SqlRowLimitsTests.mySqlSingleRowCountWithAnOffsetIsNotAPage
def test_mysql_single_row_count_with_an_offset_is_not_a_page() -> None:
    analysis = analyze("select id from owner limit 5, 1", Dialect.MYSQL_FAMILY)

    assert analysis.complete is True
    assert analysis.row_limit is False
    assert analysis.offset is True


# ported: SqlRowLimitsTests.aLiteralLimitOfOneIsASingleRowLookup
def test_a_literal_limit_of_one_is_a_single_row_lookup() -> None:
    single = analyze("select id from owner where name like ? limit 1", Dialect.POSTGRESQL)
    assert single.complete is True
    assert single.row_limit is False

    bound = analyze("select id from owner limit ?", Dialect.POSTGRESQL)
    assert bound.complete is True
    assert bound.row_limit is True

    ten = analyze("select id from owner limit 10", Dialect.POSTGRESQL)
    assert ten.complete is True
    assert ten.row_limit is True


# ported: SqlRowLimitsTests.limitAllAndLimitNullDoNotLimit
def test_limit_all_and_limit_null_do_not_limit() -> None:
    limit_all = analyze("select id from owner limit all", Dialect.POSTGRESQL)
    assert limit_all.complete is True
    assert limit_all.row_limit is False

    limit_null = analyze("select id from owner limit null offset ?", Dialect.POSTGRESQL)
    assert limit_null.complete is True
    assert limit_null.row_limit is False
    assert limit_null.offset is True


# ported: SqlRowLimitsTests.fetchFirstRowsOnly
def test_fetch_first_rows_only() -> None:
    bound = analyze("select id from owner fetch first ? rows only", Dialect.POSTGRESQL)
    assert bound.complete is True
    assert bound.row_limit is True

    ties = analyze("select id from owner fetch next 20 rows with ties", Dialect.POSTGRESQL)
    assert ties.complete is True
    assert ties.row_limit is True

    one = analyze("select id from owner fetch first 1 row only", Dialect.POSTGRESQL)
    assert one.complete is True
    assert one.row_limit is False

    implicit_one = analyze("select id from owner fetch first row only", Dialect.POSTGRESQL)
    assert implicit_one.complete is True
    assert implicit_one.row_limit is False


# ported: SqlRowLimitsTests.sqlServerOffsetFetchIsAPageWithAnOffset
def test_sql_server_offset_fetch_is_a_page_with_an_offset() -> None:
    page = analyze("select id from owner order by id offset ? rows fetch next ? rows only", Dialect.POSTGRESQL)
    first = analyze("select id from owner offset 0 rows fetch next 10 rows only", Dialect.POSTGRESQL)

    assert page.complete is True
    assert page.row_limit is True
    assert page.offset is True
    assert page.order_by is True
    assert first.complete is True
    assert first.row_limit is True
    assert first.offset is False


# ported: SqlRowLimitsTests.sqlServerTop
def test_sql_server_top() -> None:
    assert analyze("select top (10) id from owner", Dialect.POSTGRESQL).row_limit is True
    star = analyze("select top 10 * from owner", Dialect.POSTGRESQL)
    assert star.complete is True
    assert star.row_limit is True
    assert analyze("select top 10 id from owner", Dialect.POSTGRESQL).row_limit is True
    assert analyze("select distinct top (?) id from owner", Dialect.POSTGRESQL).row_limit is True
    top_one = analyze("select top 1 id from owner", Dialect.POSTGRESQL)
    assert top_one.complete is True
    assert top_one.row_limit is False
    top_paren_one = analyze("select top (1) id from owner", Dialect.POSTGRESQL)
    assert top_paren_one.complete is True
    assert top_paren_one.row_limit is False
    assert analyze("select top (10) count(*) from owner", Dialect.POSTGRESQL).constant_or_aggregate_projection is True


# ported: SqlRowLimitsTests.aStatementWithoutALimitIsNotAPage
def test_a_statement_without_a_limit_is_not_a_page() -> None:
    analysis = analyze("select id from owner where id > ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is False
    assert analysis.offset is False


# ported: SqlRowLimitsTests.aColumnNamedOffsetIsNotAnOffset
def test_a_column_named_offset_is_not_an_offset() -> None:
    first = analyze("select t.offset, t.limit from t", Dialect.POSTGRESQL)
    assert first.complete is True
    assert first.offset is False
    assert first.row_limit is False

    second = analyze("select t.offset from t order by t.offset", Dialect.POSTGRESQL)
    assert second.complete is True
    assert second.offset is False
    assert second.order_by is True

    third = analyze("select id from t where offset = ?", Dialect.POSTGRESQL)
    assert third.complete is True
    assert third.offset is False


# ported: SqlRowLimitsTests.keywordsAreReadCaseInsensitivelyAcrossLines
def test_keywords_are_read_case_insensitively_across_lines() -> None:
    analysis = analyze("SELECT ID FROM OWNER\nORDER\n  BY ID\nLIMIT 10 OFFSET 20", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.order_by is True
    assert analysis.row_limit is True
    assert analysis.offset is True


# ported: SqlRowLimitsTests.oracleRownumWrappersAreNotRead
def test_oracle_rownum_wrappers_are_not_read() -> None:
    analysis = analyze("select * from (select o.*, rownum r from owner o) where r <= 10", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is False


# ported: SqlRowLimitsTests.anOrderByInASubqueryDoesNotOrderTheOuterQuery
def test_an_order_by_in_a_subquery_does_not_order_the_outer_query() -> None:
    analysis = analyze("select * from (select id from owner order by id) o limit ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.order_by is False


# ported: SqlRowLimitsTests.anOrderByInAWindowDoesNotOrderTheOuterQuery
def test_an_order_by_in_a_window_does_not_order_the_outer_query() -> None:
    analysis = analyze(
        "select id, row_number() over (order by id) from owner limit ? offset ?",
        Dialect.POSTGRESQL,
    )

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.order_by is False
    assert (
        _paged_without_order(
            "select id, rank() over (partition by a order by b) from owner limit ?",
            Dialect.POSTGRESQL,
        )
        is True
    )


# ported: SqlRowLimitsTests.aLimitInASubqueryIsNotTheOuterQuerysLimit
def test_a_limit_in_a_subquery_is_not_the_outer_querys_limit() -> None:
    analysis = analyze("select * from owner where id in (select id from pet limit ?)", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is False
    assert analysis.offset is False


# ported: SqlRowLimitsTests.aCommonTableExpressionIsReadThroughToItsFinalSelect
def test_a_common_table_expression_is_read_through_to_its_final_select() -> None:
    outer = analyze("with o as (select id from owner order by id) select * from o limit ?", Dialect.POSTGRESQL)
    inner = analyze("with o as (select id from owner order by id limit ?) select * from o", Dialect.POSTGRESQL)
    recursive = analyze(
        "with recursive t(n) as (select 1 union all select n + 1 from t where n < 5) select n from t limit ?",
        Dialect.POSTGRESQL,
    )

    assert outer.complete is True
    assert outer.select is True
    assert outer.row_limit is True
    assert outer.order_by is False
    assert inner.complete is True
    assert inner.row_limit is False
    assert recursive.complete is True
    assert recursive.row_limit is True
    assert recursive.set_operation is False


# ported: SqlRowLimitsTests.aCommonTableExpressionThatEndsInAWriteIsNotASelect
def test_a_common_table_expression_that_ends_in_a_write_is_not_a_select() -> None:
    analysis = analyze(
        "with o as (select id from owner) delete from pet where owner_id in (select id from o)",
        Dialect.POSTGRESQL,
    )

    assert analysis.complete is True
    assert analysis.select is False


# ported: SqlRowLimitsTests.setOperationsAreFlaggedForTheCallerToSkip
def test_set_operations_are_flagged_for_the_caller_to_skip() -> None:
    assert analyze("select id from a union select id from b limit ?", Dialect.POSTGRESQL).set_operation is True
    assert analyze("select id from a intersect select id from b", Dialect.POSTGRESQL).set_operation is True
    assert analyze("select id from a except select id from b", Dialect.POSTGRESQL).set_operation is True
    subquery_union = analyze(
        "select id from a where id in (select id from b union select id from c) limit ?",
        Dialect.POSTGRESQL,
    )
    assert subquery_union.complete is True
    assert subquery_union.set_operation is False


# ported: SqlRowLimitsTests.keywordsInCommentsAreIgnored
def test_keywords_in_comments_are_ignored() -> None:
    c1 = analyze("select id from owner /* order by id */ limit ?", Dialect.POSTGRESQL)
    assert c1.complete is True
    assert c1.row_limit is True
    assert c1.order_by is False

    c2 = analyze("select id from owner -- order by id\n limit ?", Dialect.POSTGRESQL)
    assert c2.complete is True
    assert c2.row_limit is True
    assert c2.order_by is False

    c3 = analyze("select id from owner order by id /* limit ? */", Dialect.POSTGRESQL)
    assert c3.complete is True
    assert c3.order_by is True
    assert c3.row_limit is False

    c4 = analyze("select id from owner -- limit ?\n", Dialect.POSTGRESQL)
    assert c4.complete is True
    assert c4.row_limit is False


# ported: SqlRowLimitsTests.mySqlHashCommentsHideAndFakeKeywords
def test_mysql_hash_comments_hide_and_fake_keywords() -> None:
    hidden = analyze("select id from owner # order by id\n limit ? offset ?", Dialect.MYSQL_FAMILY)
    faked = analyze("select id from owner order by id # limit ?\n", Dialect.MYSQL_FAMILY)

    assert hidden.complete is True
    assert hidden.order_by is False
    assert hidden.row_limit is True
    assert faked.complete is True
    assert faked.order_by is True
    assert faked.row_limit is False


# ported: SqlRowLimitsTests.keywordsInStringsAndQuotedNamesAreIgnored
def test_keywords_in_strings_and_quoted_names_are_ignored() -> None:
    for sql in (
        "select 'order by id limit 5' from owner",
        'select "limit", "order" from owner',
        "select `limit` from owner",
        "select [limit] from owner",
    ):
        analysis = analyze(sql, Dialect.SQLITE)
        assert analysis.complete is True
        assert analysis.row_limit is False

    no_offset = analyze("select id from owner where note = 'a limit ? offset ?' limit ?", Dialect.SQLITE)
    assert no_offset.complete is True
    assert no_offset.row_limit is True
    assert no_offset.offset is False

    no_order = analyze("select id from owner where note = 'order by x' limit ?", Dialect.SQLITE)
    assert no_order.complete is True
    assert no_order.row_limit is True
    assert no_order.order_by is False


# ported: SqlRowLimitsTests.keywordsInDollarQuotedBodiesAreIgnored
def test_keywords_in_dollar_quoted_bodies_are_ignored() -> None:
    first = analyze("select $$ limit 5 order by x $$ from owner", Dialect.POSTGRESQL)
    assert first.complete is True
    assert first.row_limit is False

    second = analyze("select $body$ order by x $body$ from owner limit ?", Dialect.POSTGRESQL)
    assert second.complete is True
    assert second.row_limit is True
    assert second.order_by is False

    assert _paged_without_order("select $1 from owner limit $2", Dialect.POSTGRESQL) is True


# ported: SqlRowLimitsTests.constantAndAggregateProjections
def test_constant_and_aggregate_projections() -> None:
    assert analyze("select count(*) from owner limit ?", Dialect.POSTGRESQL).constant_or_aggregate_projection is True
    assert analyze("select 1 from owner limit 1", Dialect.POSTGRESQL).constant_or_aggregate_projection is True
    assert (
        analyze(
            "select exists (select 1 from owner where id = ?)",
            Dialect.POSTGRESQL,
        ).constant_or_aggregate_projection
        is True
    )
    assert analyze("select distinct 1 from owner limit ?", Dialect.POSTGRESQL).constant_or_aggregate_projection is True
    grouped = analyze("select id, count(*) from owner group by id limit ?", Dialect.POSTGRESQL)
    assert grouped.complete is True
    assert grouped.constant_or_aggregate_projection is False
    star = analyze("select * from owner limit ?", Dialect.POSTGRESQL)
    assert star.complete is True
    assert star.constant_or_aggregate_projection is False


# ported: SqlRowLimitsTests.theExistsByShapeIsAnEqualityOnlyLookup
def test_the_exists_by_shape_is_an_equality_only_lookup() -> None:
    analysis = analyze("select c1_0.id from c c1_0 where c1_0.a=? and c1_0.b=? limit ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.offset is False
    assert analysis.equality_only_where is True


# ported: SqlRowLimitsTests.equalityTermsAcceptBindsAndLiteralsOfEveryStyle
def test_equality_terms_accept_binds_and_literals_of_every_style() -> None:
    for sql in (
        "select id from t where a = ? limit ?",
        "select id from t where a = ?1 and b = ?2 limit ?",
        "select id from t where a = $1 and b = $2 limit $3",
        "select id from t where a = :a and b = @b limit ?",
        "select id from t where \"a\" = 5 and t.active = true and n = 'x' limit ?",
        "select id from t where a = ?::uuid order by id",
    ):
        analysis = analyze(sql, Dialect.POSTGRESQL)
        assert analysis.complete is True
        assert analysis.equality_only_where is True


# ported: SqlRowLimitsTests.anythingButEqualityTermsIsNotEqualityOnly
def test_anything_but_equality_terms_is_not_equality_only() -> None:
    for where in (
        "a = ? or b = ?",
        "a in (?, ?)",
        "a like ?",
        "a between ? and ?",
        "a < ?",
        "a >= ?",
        "a <> ?",
        "a is null",
        "not a = ?",
        "a = ? and b is not null",
        "a = (select max(id) from u)",
        "a = b",
        "lower(a) = ?",
        "exists (select 1 from u)",
        "a = ? and (b = ? or c = ?)",
    ):
        analysis = analyze(f"select id from t where {where} limit ?", Dialect.POSTGRESQL)
        assert analysis.complete is True
        assert analysis.equality_only_where is False

    no_where = analyze("select id from t limit ?", Dialect.POSTGRESQL)
    assert no_where.complete is True
    assert no_where.equality_only_where is False


# ported: SqlRowLimitsTests.orFilterWithALimitIsNotALookup
def test_or_filter_with_a_limit_is_not_a_lookup() -> None:
    analysis = analyze("select id from t where a=? or b=? limit ?", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.equality_only_where is False


# ported: SqlRowLimitsTests.dialectSpecificTextTheLexerCannotClassifyIsIncomplete
def test_dialect_specific_text_the_lexer_cannot_classify_is_incomplete() -> None:
    cases = (
        ("select data #>> '{a}' from owner limit ?", Dialect.POSTGRESQL, "A # in the statement is not a comment."),
        ("select * from #temp limit 5", Dialect.POSTGRESQL, "A # in the statement is not a comment."),
        (
            "select id from owner where note = 'a\\' limit ?",
            Dialect.POSTGRESQL,
            "A string holds a backslash, whose escape rules depend on the dialect.",
        ),
        (
            "select /*! straight_join */ id from owner limit ?",
            Dialect.POSTGRESQL,
            "A MySQL or MariaDB executable comment may hold statement text.",
        ),
        (
            "select id from owner /* a /* nested */ order by id */ limit ?",
            Dialect.POSTGRESQL,
            "A comment in the statement is nested.",
        ),
        (
            "select id from owner limit ?; select id from pet",
            Dialect.POSTGRESQL,
            "The text holds more than one statement.",
        ),
        ("select id from (owner limit ?", Dialect.POSTGRESQL, "The statement's parentheses do not balance."),
        ("select id from owner) limit ?", Dialect.POSTGRESQL, "The statement's parentheses do not balance."),
        ("(select id from a) union (select id from b)", Dialect.POSTGRESQL, "The statement starts with a parenthesis."),
        ("with x as (select 1) ", Dialect.POSTGRESQL, "The statement after its WITH clause was not found."),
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
            Dialect.POSTGRESQL,
            "A string holds a backslash, whose escape rules depend on the dialect.",
        ),
        (
            "select id from t where note like q'[it's LIMIT 10 and it's fine]'",
            Dialect.POSTGRESQL,
            "An Oracle alternative-quoted string, whose quotes this reader does not follow.",
        ),
        (
            "select id from t /*M! ORDER BY id */ limit 10",
            Dialect.POSTGRESQL,
            "A MySQL or MariaDB executable comment may hold statement text.",
        ),
        ("select id from t limit ((1))+1", Dialect.POSTGRESQL, "The LIMIT count is not a plain number or bind."),
        ("select id from t limit (2 - 1)", Dialect.POSTGRESQL, "The LIMIT count is not a plain number or bind."),
        ("select id from t limit (a, b)", Dialect.POSTGRESQL, "The LIMIT count is not a plain number or bind."),
        ("select top (100) percent id from t", Dialect.POSTGRESQL, "TOP ... PERCENT is not a row count."),
        ("select top (n + 1) id from t", Dialect.POSTGRESQL, "The TOP count is not a plain number or bind."),
        (
            "select id from t offset 0 rows fetch next (n + 1) rows only",
            Dialect.POSTGRESQL,
            "The FETCH row count is not a plain number or bind.",
        ),
        (
            "select id from t offset 0 rows fetch next 5 widgets",
            Dialect.POSTGRESQL,
            "The FETCH clause is not FETCH FIRST|NEXT n ROWS ONLY or WITH TIES.",
        ),
    )
    for sql, dialect, expected_reason in cases:
        analysis = analyze(sql, dialect)
        assert analysis.complete is False
        assert analysis.incomplete_reason == expected_reason
        assert analysis.row_limit is False
        assert analysis.order_by is False


# ported: SqlRowLimitsTests.aTrailingSemicolonIsTheSameStatement
def test_a_trailing_semicolon_is_the_same_statement() -> None:
    analysis = analyze("select id from owner limit ?;", Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True


# ported: SqlRowLimitsTests.statementsThatAreNotSelectsAreCompleteAndNotCounted
def test_statements_that_are_not_selects_are_complete_and_not_counted() -> None:
    for sql in (
        "insert into owner (name) values (?)",
        "update owner set name = ? where id = ?",
        "delete from owner where id = ?",
        "show tables",
        "call refresh()",
        "set search_path = public",
    ):
        analysis = analyze(sql, Dialect.POSTGRESQL)
        assert analysis.complete is True
        assert analysis.select is False
        assert analysis.row_limit is False


# ported: SqlRowLimitsTests.aStatementTheNormalizerLexesTheSameWayHidesNothingFromThisReader
def test_a_statement_the_normalizer_lexes_the_same_way_hides_nothing_from_this_reader() -> None:
    sql = "select id from owner where name = 'order by x' /* limit 3 */ order by id limit ?"

    analysis = analyze(sql, Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.order_by is True
    assert analysis.row_limit is True


# ported: SqlRowLimitsTests.anEmptyHashCommentEndsAtItsLineAndAtTheEndOfTheText
def test_an_empty_hash_comment_ends_at_its_line_and_at_the_end_of_the_text() -> None:
    trailing = analyze("select id from owner limit ? #", Dialect.MYSQL_FAMILY)
    empty = analyze("select id from owner #\norder by id\nlimit ? offset ?", Dialect.MYSQL_FAMILY)

    assert trailing.complete is True
    assert trailing.row_limit is True
    assert empty.complete is True
    assert empty.order_by is True


# ported: SqlRowLimitsTests.aHashCommentThatReadsLikeProseIsAComment
def test_a_hash_comment_that_reads_like_prose_is_a_comment() -> None:
    analysis = analyze("select id from owner # the page of owners\n limit ? offset ?", Dialect.MYSQL_FAMILY)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert analysis.order_by is False


# ported: SqlRowLimitsTests.equalityTermsMayBeGroupedAndSigned
def test_equality_terms_may_be_grouped_and_signed() -> None:
    assert analyze("select id from t where (id = ?) limit ?", Dialect.POSTGRESQL).equality_only_where is True
    assert (
        analyze(
            "select id from t where (a = ? and b = ?) and c = ? limit ?",
            Dialect.POSTGRESQL,
        ).equality_only_where
        is True
    )
    assert analyze("select id from t where id = -1 limit ?", Dialect.POSTGRESQL).equality_only_where is True
    or_grouped = analyze("select id from t where (a = ? or b = ?) limit ?", Dialect.POSTGRESQL)
    assert or_grouped.complete is True
    assert or_grouped.equality_only_where is False
    assert analyze("select id from t where (a = ? limit ?", Dialect.POSTGRESQL).complete is False
    signed_col = analyze("select id from t where id = -a limit ?", Dialect.POSTGRESQL)
    assert signed_col.complete is True
    assert signed_col.equality_only_where is False


# ported: SqlRowLimitsTests.parenthesisedAndNullProjectionsAreConstantOrAggregate
def test_parenthesised_and_null_projections_are_constant_or_aggregate() -> None:
    for projection in ("(count(*))", "(1)", "null", "((count(*)))", "(exists (select 1))"):
        analysis = analyze(f"select {projection} from owner limit ?", Dialect.POSTGRESQL)
        assert analysis.complete is True
        assert analysis.constant_or_aggregate_projection is True

    expr = analyze("select (a + b) from owner limit ?", Dialect.POSTGRESQL)
    assert expr.complete is True
    assert expr.constant_or_aggregate_projection is False


# ported: SqlRowLimitsTests.aLiteralOneInParenthesesIsStillASingleRow
def test_a_literal_one_in_parentheses_is_still_a_single_row() -> None:
    limit_one = analyze("select id from t where a > ? limit ((1))", Dialect.POSTGRESQL)
    assert limit_one.complete is True
    assert limit_one.row_limit is False

    offset_zero = analyze("select id from t offset (0) rows fetch next (10) rows only", Dialect.POSTGRESQL)
    assert offset_zero.complete is True
    assert offset_zero.offset is False
    assert offset_zero.row_limit is True


# ported: SqlRowLimitsTests.textAfterANonAsciiCharacterIsLexedAsTheNormalizerDoes
def test_text_after_a_non_ascii_character_is_lexed_as_the_normalizer_does() -> None:
    sql = "select\u2003id from t where a = \u20ac1 limit ?"

    analysis = analyze(sql, Dialect.POSTGRESQL)

    assert analysis.complete is True
    assert analysis.row_limit is True
    assert row_limits_mod.MAX_SCAN_LENGTH == _MAX_SCAN_LENGTH


# ported: SqlRowLimitsTests.orderSiblingsByIsAnOrderBy
def test_order_siblings_by_is_an_order_by() -> None:
    analysis = analyze(
        "select name from emp start with mgr is null connect by prior id = mgr order siblings by name"
        " fetch first ? rows only",
        Dialect.POSTGRESQL,
    )

    assert analysis.complete is True
    assert analysis.order_by is True
    assert analysis.row_limit is True


# derived: scenario S8 and Gate 0 probe (DB-API %s, %(name)s, and PostgreSQL ::TYPE casts on LIMIT/OFFSET binds)
def test_dbapi_pyformat_and_format_binds_are_values() -> None:
    pyformat = analyze("select id from t where a = %(p)s and b = %s limit %(l)s", Dialect.POSTGRESQL)
    assert pyformat.complete is True
    assert pyformat.row_limit is True
    assert pyformat.equality_only_where is True

    psycopg_cast = analyze(
        'select owner.id from owner where owner."Name" = %(Name_1)s::VARCHAR'
        " limit %(param_1)s::INTEGER offset %(param_2)s::INTEGER",
        Dialect.POSTGRESQL,
    )
    assert psycopg_cast.complete is True
    assert psycopg_cast.row_limit is True
    assert psycopg_cast.offset is True
    assert psycopg_cast.equality_only_where is True

    asyncpg_cast = analyze(
        'select owner.id from owner where owner."Name" = $1::VARCHAR limit $2::INTEGER',
        Dialect.POSTGRESQL,
    )
    assert asyncpg_cast.complete is True
    assert asyncpg_cast.row_limit is True
    assert asyncpg_cast.offset is False
    assert asyncpg_cast.equality_only_where is True

    spaced_modulo = analyze("select id from t where a = % s limit ?", Dialect.POSTGRESQL)
    assert spaced_modulo.complete is True
    assert spaced_modulo.equality_only_where is False


READ = "select child.parent_id, child.id from child where"


@pytest.mark.parametrize(
    "sql",
    [
        f"{READ} child.parent_id in (?, ?)",
        f"{READ} child.parent_id in (%(keys_1)s::grade, %(keys_2)s::grade)",
        f"{READ} child.parent_id in ($1::INTEGER, $2::INTEGER) order by child.id",
        f"{READ} child.parent_id in (?) and (child.kind = ? or child.kind = ?)",
        f"{READ} (child.parent_id, child.id) in (values (?, ?), (?, ?))",
        "select t.a as t_a, t.b as t_b, t.id as t_id from t where (t.a, t.b) in ((?, ?), (?, ?))",
    ],
)
def test_a_read_by_the_keys_it_selects_first_is_told_apart(sql: str) -> None:
    assert analyze(sql).reads_by_keys is True


@pytest.mark.parametrize(
    "sql",
    [
        "select child.parent_id from child",
        READ,
        f"{READ} child.id in (?, ?)",
        f"{READ} child.parent_id",
        f"{READ} child.parent_id > (?)",
        f"{READ} child.parent_id not in (?, ?)",
        f"{READ} child.parent_id in unnest(?)",
        f"{READ} child.parent_id in ()",
        f"{READ} child.parent_id in (select id from parent where id in (?, ?))",
        f"{READ} child.parent_id in (cast(? as integer))",
        f"{READ} child.parent_id in (?, ?) is not true",
        f"{READ} child.parent_id in (?, ?) or child.kind = ?",
        f"{READ} child.parent_id in (?, ?) and child.kind = ? or child.id = ?",
        f"{READ} child.parent_id in (?, ?) union all {READ} child.id > ?",
        f"{READ} (child.id, child.parent_id) in ((?, ?), (?, ?))",
        f"{READ} (child.parent_id = child.id) in (?, ?)",
        f"{READ} (?, child.parent_id) in ((?, ?), (?, ?))",
    ],
)
def test_a_read_that_only_resembles_one_by_keys_is_complete_and_not_taken_for_it(sql: str) -> None:
    analysis = analyze(sql)
    assert (analysis.complete, analysis.reads_by_keys) == (True, False)
