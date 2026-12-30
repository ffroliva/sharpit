"""``in``, ``values``, ``like``, ``ilike`` and ``array`` are keywords only as whole words, as in BootUI 2.8.0.

An identifier that ends in one (``check_in``, ``order_values``) opens no list, no row and no predicate.
"""

from __future__ import annotations

import itertools

import pytest

from sharpit.engine.capture.sqlscan import normalize_sql
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, Shape, statement_shape

READ = (Dialect.POSTGRESQL, Dialect.SQLITE, Dialect.MYSQL_FAMILY)
STRINGS = (Dialect.SQLITE, Dialect.MYSQL_FAMILY)  # a ``"..."`` run is hidden there; on PostgreSQL it is a name
SECRET = "sk_" + "live_" + "a1B2" * 6


def _shape(sql: str, dialect: Dialect) -> Shape:
    return statement_shape(Masker(Exposure.MASKED, True), sql, dialect)


# ported: SqlStatementNormalizerTests.collapsesInListsButNotProjectionsOrArguments
@pytest.mark.parametrize(
    ("function", "dialect"),
    [
        *itertools.product(["check_in", "a€in"], READ),
        ("check$in", Dialect.POSTGRESQL),
        ("check$in", Dialect.MYSQL_FAMILY),  # SQLite reads ``$in`` as a bind parameter
    ],
)
def test_an_identifier_ending_in_in_keeps_its_arguments(function: str, dialect: Dialect) -> None:
    sql = f"select {function}(1, 2) from visits where id in (3, 4)"

    assert normalize_sql(sql, dialect) == f"select {function}(?, ?) from visits where id in (?)"


@pytest.mark.parametrize("dialect", READ)
@pytest.mark.parametrize("gap", ["\n", " /* c */ ", " -- c\n"])
def test_a_break_after_the_identifier_does_not_make_it_a_keyword(gap: str, dialect: Dialect) -> None:
    assert normalize_sql(f"select check_in{gap}(1, 2)", dialect) == "select check_in (?, ?)"


@pytest.mark.parametrize("dialect", READ)
def test_placeholders_after_an_identifier_ending_in_in_are_not_folded(dialect: Dialect) -> None:
    sql = "select check_in(?, ?) from visits where id in (?, ?)"

    assert normalize_sql(sql, dialect) == "select check_in(?, ?) from visits where id in (?)"


@pytest.mark.parametrize(
    "sql",
    [
        'select x_in("createdAt")',
        'insert into t_values ("createdAt")',
        'select x_like "createdAt"',
        'select x_ilike "createdAt"',
    ],
)
def test_postgresql_shows_the_quoted_name_after_the_identifier(sql: str) -> None:
    assert normalize_sql(sql, Dialect.POSTGRESQL) == sql


@pytest.mark.parametrize("dialect", STRINGS)
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('select x_in("hunter2x", "b")', "select x_in(?, ?)"),
        ('insert into t_values ("hunter2x", "b")', "insert into t_values (?, ?)"),
        ('select x_like "hunter2x"', "select x_like ?"),
        ('select x_ilike "hunter2x"', "select x_ilike ?"),
    ],
)
def test_sqlite_and_mysql_hide_the_quoted_value_after_the_identifier(sql: str, expected: str, dialect: Dialect) -> None:
    assert normalize_sql(sql, dialect) == expected


@pytest.mark.parametrize("sql", ['select x_in ("{}")', 'insert into t_values ("{}")', 'select x_like "{}"'])
def test_postgresql_hides_a_secret_shaped_name_after_the_identifier(sql: str) -> None:
    assert _shape(sql.format(SECRET), Dialect.POSTGRESQL).text == sql.replace('"{}"', "?")


def test_mysql_hides_a_quoted_value_in_a_bracket_after_an_identifier_ending_in_array() -> None:
    assert normalize_sql('select x_array ["hunter2x"]', Dialect.MYSQL_FAMILY) == "select x_array [?]"


def test_a_bracket_after_an_identifier_ending_in_array_is_read_as_after_any_name() -> None:
    assert normalize_sql("select x_array [true]", Dialect.MYSQL_FAMILY) == "select x_array [true]"


@pytest.mark.parametrize("dialect", READ)
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('select 1 from t where id in ("hunter2x", "b")', "select ? from t where id in (?)"),
        ("select 1 from t where `col`in(1,2)", "select ? from t where `col`in(?)"),
        ("select 1 from t where id/* c */in/* c */(1, 2)", "select ? from t where id in (?)"),
        ("select 1 from t where id\nIN\n(1, 2)", "select ? from t where id IN (?)"),
        ('insert into t values ("hunter2x", "b")', "insert into t values (?, ?)"),
        ('select 1 from t where a like "hunter2x"', "select ? from t where a like ?"),
        ('select 1 from t where a ilike "hunter2x"', "select ? from t where a ilike ?"),
    ],
)
def test_the_keyword_itself_still_hides_and_folds(sql: str, expected: str, dialect: Dialect) -> None:
    assert normalize_sql(sql, dialect) == expected


@pytest.mark.parametrize(
    ("dialect", "column"), [(Dialect.POSTGRESQL, '"col"'), (Dialect.SQLITE, "?"), (Dialect.MYSQL_FAMILY, "?")]
)
def test_a_quoted_column_directly_before_in_still_opens_a_list(dialect: Dialect, column: str) -> None:
    assert normalize_sql('select a from t where "col"in(1,2)', dialect) == f"select a from t where {column}in(?)"


def test_a_bracket_after_the_keyword_array_is_still_a_subscript() -> None:
    assert normalize_sql("select array [true]", Dialect.MYSQL_FAMILY) == "select array [?]"


@pytest.mark.parametrize("dialect", READ)
@pytest.mark.parametrize("sql", ["select x_in(1, 2)", "select x_like 1", "select x_ilike 'a'"])
def test_a_literal_after_the_identifier_is_not_a_predicate_literal(sql: str, dialect: Dialect) -> None:
    assert _shape(sql, dialect).predicate_literal_count == 0


@pytest.mark.parametrize("dialect", READ)
@pytest.mark.parametrize(
    ("sql", "count"),
    [
        ("select x_in(1, 2) from t where id in (3, 4)", 2),
        ("select x_like from t where a like 'b'", 1),
        ("select x_ilike from t where a ilike 'b'", 1),
        ("select a from t where x_in = 1", 1),
    ],
)
def test_a_literal_in_a_predicate_beside_the_identifier_still_counts(sql: str, count: int, dialect: Dialect) -> None:
    assert _shape(sql, dialect).predicate_literal_count == count
