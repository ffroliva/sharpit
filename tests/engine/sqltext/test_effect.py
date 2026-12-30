"""Statement effect classification (``sharpit.engine.sqltext.effect``) across dialects and SQL forms."""

from __future__ import annotations

import pytest

from sharpit.engine.sqltext import Dialect, statement_effect

PG = Dialect.POSTGRESQL
MYSQL = Dialect.MYSQL_FAMILY
SQLITE = Dialect.SQLITE
ORACLE = Dialect.UNSUPPORTED
SUPPORTED = (PG, MYSQL, SQLITE)


@pytest.mark.parametrize("dialect", SUPPORTED)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT delete FROM perm",
        "SELECT update FROM perm",
        "SELECT insert FROM perm",
        "SELECT merge FROM perm",
        "SELECT replace FROM perm",
        "SELECT (delete) FROM perm",
        "SELECT COALESCE(delete, 0) FROM perm",
        "SELECT a FROM t WHERE (delete = 1)",
        "SELECT a AS delete FROM perm",
        "SELECT COUNT(a) delete FROM t",
        "SELECT a FROM (SELECT 1 AS a) update",
        "SELECT INSERT(name, 1, 2, 'x') FROM t",
        "SELECT (INSERT(name, 1, 2, 'x')) FROM t",
        "SELECT REPLACE(name, 'a', 'b') FROM t",
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM t FOR NO KEY UPDATE",
        "WITH c AS (SELECT delete FROM perm) SELECT * FROM c",
        "WITH c(delete) AS (SELECT 1) SELECT * FROM c",
        "WITH c AS (SELECT 1 AS a) SELECT COUNT(a) delete FROM c",
        "WITH c AS (SELECT INSERT(name, 1, 2, 'x') FROM t) SELECT * FROM c",
    ],
)
def test_non_write_keywords_and_locking_reads_are_not_recorded_as_writes(dialect: Dialect, sql: str) -> None:
    assert statement_effect(sql, dialect) == "unknown"


@pytest.mark.parametrize("dialect", SUPPORTED)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a INTO new_t FROM t",
        "WITH c AS (SELECT 1) SELECT a INTO new_t FROM c",
        "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
        "WITH u AS (UPDATE t SET a = 1 RETURNING *) SELECT * FROM u",
        "WITH i AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM i",
        "WITH m AS (MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET a = 1 RETURNING *) "
        "SELECT * FROM m",
        "WITH d(id) AS MATERIALIZED (DELETE FROM t RETURNING id) SELECT * FROM d",
        "WITH d(id) AS NOT MATERIALIZED (DELETE FROM t RETURNING id) SELECT * FROM d",
        "WITH c AS (SELECT 1), d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
        "WITH c AS (SELECT 1) DELETE FROM t",
        "WITH c AS (SELECT 1) UPDATE t SET a = 1",
        "WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c",
        "WITH c AS (SELECT 1) MERGE INTO t USING c ON t.id = c.id WHEN MATCHED THEN DELETE",
        "WITH c AS (SELECT 1) REPLACE INTO t SELECT * FROM c",
        "WITH c AS (SELECT 1) REPLACE t SELECT * FROM c",
        "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET a = 1",
        "REPLACE INTO t VALUES (1)",
    ],
)
def test_real_writes_and_select_into_stay_writes(dialect: Dialect, sql: str) -> None:
    assert statement_effect(sql, dialect) == "write"


@pytest.mark.parametrize(
    ("dialect", "sql", "expected"),
    [
        (MYSQL, "SELECT a FROM t # delete later", "unknown"),
        (MYSQL, "SELECT a+# delete later", "unknown"),
        (MYSQL, "SELECT a FROM t # note\nINTO OUTFILE '/tmp/x'", "unknown"),
        (MYSQL, "SELECT a FROM t INTO OUTFILE '/tmp/x'", "write"),
        (MYSQL, "SELECT '#ff0000' FROM t", "read"),
        (MYSQL, "SELECT `#` FROM t", "read"),
        (MYSQL, "SELECT a FROM t /* # delete */", "read"),
        (MYSQL, "SELECT a FROM t -- # delete", "read"),
        (MYSQL, "SELECT `delete`, `update`, `insert`, `into`, `merge`, `replace` FROM t", "read"),
        (MYSQL, "DELETE FROM t # trailing comment", "write"),
        (MYSQL, "# leading comment\nDELETE FROM t", "unknown"),
        (PG, 'SELECT "delete", "update", "insert", "into", "merge", "replace" FROM t', "read"),
        (PG, "SELECT a FROM t /* delete */", "read"),
        (PG, "SELECT a FROM t -- delete", "read"),
        (PG, "SELECT a # b FROM t", "unknown"),
        (PG, "WITH d AS (DELETE FROM t RETURNING *) SELECT a # b FROM d", "write"),
        (SQLITE, 'SELECT "delete", "update", "insert", "into", "merge", "replace" FROM t', "read"),
        (SQLITE, "SELECT a FROM t /* delete */", "read"),
        (SQLITE, "SELECT a FROM t -- delete", "read"),
    ],
)
def test_comments_quoted_names_and_mysql_hash(dialect: Dialect, sql: str, expected: str) -> None:
    assert statement_effect(sql, dialect) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a FROM t",
        "SELECT delete FROM perm",
        "SELECT a INTO v FROM t",
        "DELETE FROM t",
        "MERGE INTO t USING s ON (t.id = s.id) WHEN MATCHED THEN UPDATE SET a = 1",
    ],
)
def test_oracle_always_returns_unknown(sql: str) -> None:
    assert statement_effect(sql, ORACLE) == "unknown"
