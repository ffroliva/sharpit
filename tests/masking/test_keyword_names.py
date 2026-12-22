"""Every statement surface over ``sql_corpus.keyword_name_rows``: names that end in a keyword, ``check_in("a", 5)``.

``sql_corpus.rows`` holds no such identifier, so the gates over it cannot see how one is read.
"""

from __future__ import annotations

import functools
from functools import partial

import pytest
from tests.masking import sql_corpus
from tests.masking import test_statement_surfaces as gates
from tests.masking.sql_corpus import Row

from sharpit.engine.sqltext import Dialect

ROWS = 200
MODES = ("mysql", "pg_valid")
READ = [name for name in gates.SURFACES if name.endswith(MODES)]
SQLITE = {
    name: partial(gates._driven, driver, Dialect.SQLITE)  # pyright: ignore[reportPrivateUsage]
    for name, driver in gates.STATEMENT_DRIVERS.items()
    if name != "test_session_sql"  # keyed by identity, which a SQLite statement lacks when the masker has no key
}


@functools.cache
def _rows(corpus: str) -> list[Row]:
    return sql_corpus.keyword_name_rows(7, ROWS, corpus)


def _surface_rows(name: str) -> list[Row]:
    return _rows(gates.GATE_CORPORA[gates._gate_mode(name)])  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("corpus", [sql_corpus.MYSQL, sql_corpus.POSTGRESQL, sql_corpus.POSTGRESQL_LEXER])
def test_the_stream_holds_each_keyword(corpus: str) -> None:
    assert {row.shape for row in _rows(corpus)} == {f"keyword_name_{keyword}" for keyword in sql_corpus.KEYWORDS}


def test_the_stream_refuses_an_unknown_dialect() -> None:
    with pytest.raises(ValueError, match="oracle"):
        sql_corpus.keyword_name_rows(7, 1, "oracle")


@pytest.mark.parametrize("name", gates._params(READ))  # pyright: ignore[reportPrivateUsage]
def test_no_literal_beside_a_keyword_name_is_visible(name: str) -> None:
    rows = _surface_rows(name)
    failing = gates.failures_visible(gates.SURFACES[name], rows)
    assert not failing, gates._summary(failing, len(rows))  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "name",
    gates._params(  # pyright: ignore[reportPrivateUsage]
        name for name in READ if name != "mysql_last_error-mysql" and name not in gates.NO_PROOF_MYSQL_ERRORS
    ),
)
def test_a_keyword_name_reads_as_any_name(name: str) -> None:
    rows = _surface_rows(name)
    failing = gates.failures_shape(gates.SURFACES[name], rows)
    assert not failing, gates._summary(failing, len(rows))  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("name", gates._params(SQLITE))  # pyright: ignore[reportPrivateUsage]
def test_sqlite_hides_every_literal_beside_a_keyword_name(name: str) -> None:
    rows = _rows(sql_corpus.MYSQL)  # both read ``"..."`` as a value
    failing = gates.failures_shape(SQLITE[name], rows)
    assert not failing, gates._summary(failing, len(rows))  # pyright: ignore[reportPrivateUsage]
