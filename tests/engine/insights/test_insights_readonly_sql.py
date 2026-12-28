"""``readonly-candidate-transaction``: which statements it accepts as a read, judged on the statement as it was sent.

Every raw statement goes the way of a real one: ``dispatch.deliver``, the SQL recorder in the statement's dialect, the
journal and its masking on read. A table or a generator that wrote the journal's answer by hand would prove nothing.
"""

from __future__ import annotations

import random
import re
from collections.abc import Iterator, Sequence
from typing import Any, Literal

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy.dialects import mysql, postgresql, sqlite  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.capture.orm_journal import SessionMeter  # noqa: E402
from sharpit.engine.collectors.insights.kinds import readonly_candidate_transaction as kind  # noqa: E402
from sharpit.engine.collectors.insights.snapshot import project  # noqa: E402
from sharpit.engine.sources import dispatch  # noqa: E402
from sharpit.engine.sqltext import Dialect, dialect_of_name  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

Answer = Literal["read", "write", "unknown"]
PG, MY, LITE, ORA, MS = "postgresql", "mysql", "sqlite", "oracle", "mssql"
WINDOW = {"startNanos": 0, "durationNanos": 1_000, "epochMillis": 1}


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _dialect(name: str) -> Dialect:
    dialect = dialect_of_name(name)
    assert dialect is not None
    return dialect


def _evaluate(statements: Sequence[tuple[str, str]], **options: Any) -> list[Answer]:
    """The kind's answer for each raw statement, run alone in the committed ORM transaction of a route of its own."""
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[sa.create_engine("sqlite://")],
        runtime_journal_sources=("sql", "orm", "transaction", "http"),
        **options,
    )
    journal = handle.context.capture.journal
    assert journal is not None
    for index, (name, raw) in enumerate(statements):
        request_id = f"r{index}"
        info = RequestInfo(request_id, handle.context.context_id, "GET", "/x", None, 0, None)
        token = REQUEST.set(info)
        try:
            dispatch.deliver(
                dispatch.SqlEvent("sqlalchemy", raw, (), False, None, 0, 10, 1, None, "c1", None, _dialect(name)),
                [handle.context],
            )
        finally:
            REQUEST.reset(token)
        meter = SessionMeter(request_id)
        meter.statement(10, None)
        orm = meter.event()
        assert orm is not None
        journal.offer(orm)
        journal.offer({
            "source": "transaction", "requestId": request_id, "thread": meter.thread, "rolledBack": False,
            "nested": False, "savepoint": False, "readOnly": False, "rollbackOnly": False, "failureClass": None,
            "begun": True, "boundaryKnown": True, "ormSession": True, **WINDOW,
        })  # fmt: skip
        journal.offer({"source": "http", "requestId": request_id, "route": f"GET /{index}", "status": 200, **WINDOW})
    evaluation = kind.evaluate(project(journal))
    read = {finding.subject for finding in evaluation.findings}
    wrote = evaluation.eligible - len(read)
    answers: list[Answer] = ["read" if f"GET /{i}" in read else "unknown" for i in range(len(statements))]
    # of several statements the answer is only whether each is a read
    if len(statements) == 1 and wrote:
        return ["write"]
    return answers


LONG_LABELS = [f't.a{i} AS "longName{i}"' for i in range(90)]  # over the 2,000 characters that the journal stores

# One raw statement of each form, the database it is written for and the answer.
FORMS: tuple[tuple[str, str, Answer], ...] = (
    # a quoted name that is called: the text shows "?" where the name stood
    (PG, 'SELECT "doWrite"(1)', "unknown"),
    (PG, 'SELECT app."f"(1)', "unknown"),
    (PG, 'SELECT "app"."f"(1)', "unknown"),
    (PG, 'SELECT "count"(1)', "unknown"),
    (PG, 'SELECT U&"d\\0061ta"(1)', "unknown"),
    (PG, 'SELECT * FROM "f"(1) AS x', "unknown"),
    (LITE, 'SELECT "f"(1)', "unknown"),
    (LITE, "SELECT [f](1)", "unknown"),
    (LITE, "SELECT `f`(1)", "unknown"),
    (MY, "SELECT `f`(1)", "unknown"),
    (MY, "SELECT `f` (1)", "unknown"),
    (MY, "SELECT `app`.`f`(1)", "unknown"),
    (MY, 'SELECT "f"(1)', "unknown"),
    # a name in quotes that nothing calls, in the quotes of the statement's own database
    (PG, 'SELECT "t"."id" FROM "t"', "read"),
    (PG, 'SELECT "user".id, "user".name FROM "user" WHERE "user".id = %(id_1)s', "read"),
    (PG, "SELECT `t`.id FROM t", "unknown"),
    (PG, "SELECT [t].id FROM t", "unknown"),
    (MY, "SELECT [t].id FROM t", "unknown"),
    (LITE, "SELECT [t].id, `t`.a FROM t", "read"),
    # a quote in a quoted name opens no string, so it hides no call
    (MY, "SELECT a AS `customer's name`, do_write(b) AS `customer's id` FROM t", "unknown"),
    (LITE, "SELECT a AS `customer's name`, do_write(b) AS `customer's id` FROM t", "unknown"),
    (MY, "SELECT a AS `customer's name`, b AS `customer's id` FROM t", "read"),
    # cut at an operator, or at a mark of another database
    (PG, "SELECT d #>> '{a}' FROM t FOR UPDATE", "unknown"),
    (PG, "SELECT a FROM t WHERE n = # p FOR UPDATE", "unknown"),
    (PG, "SELECT a FROM t WHERE n = # f(p)", "unknown"),
    (PG, "SELECT a # b FROM t", "unknown"),
    (MY, "SELECT a FROM t # note\n FOR UPDATE", "unknown"),
    (MY, "SELECT 'a\\' , f(1) , 'b'", "unknown"),
    (PG, "SELECT E'a\\'' FROM t", "unknown"),
    (LITE, "SELECT a FROM t WHERE b LIKE:x AND do_write(a)", "unknown"),
    # a backslash is a letter in SQLite; elsewhere a setting of the server decides
    (LITE, "SELECT a FROM t WHERE b = 'x\\'", "read"),
    (PG, "SELECT a FROM t WHERE b = 'x\\'", "unknown"),
    # a placeholder in a literal: the driver writes a quoted value into it, whose quotes end the literal
    (PG, "SELECT a FROM t WHERE b = '%(x)s'", "unknown"),
    (MY, "SELECT a FROM t WHERE b = 'x%s'", "unknown"),
    (MY, "SELECT a FROM t WHERE b LIKE 'x%%'", "read"),
    # a lock past what the journal stores, or past what is scanned
    (PG, f"SELECT {', '.join(LONG_LABELS)} FROM t FOR UPDATE", "unknown"),
    (PG, f"SELECT {', '.join(LONG_LABELS)} FROM t", "read"),
    (PG, f"SELECT a FROM t WHERE d = '{'x' * 20_001}' FOR UPDATE", "unknown"),
    (PG, f"SELECT a FROM t WHERE d = '{'x' * 20_001}'", "unknown"),
    # what MySQL runs, a hint, and a comment that two databases end in different places are no comments
    (MY, "SELECT a FROM t /*! FOR UPDATE */", "unknown"),
    (MY, "SELECT 1 /*!40001 , f(2) */ FROM t", "unknown"),
    (MY, "SELECT 1 /*M! , f(2) */ FROM t", "unknown"),
    (MY, "SELECT a /*! INTO OUTFILE '/tmp/x' */ FROM t", "unknown"),
    (MY, "SELECT /*+ SET_VAR(sql_mode='') */ a FROM t", "unknown"),
    (PG, "SELECT a /* x /* y */ , do_write(1) /* */ */ FROM t", "unknown"),
    (LITE, "SELECT a -- x\r ' \n , do_write(1) -- '", "unknown"),
    (MY, "SELECT 1 --do_write(1)", "unknown"),
    (PG, "/* page */ SELECT a FROM t", "read"),
    (PG, "SELECT a FROM t -- note", "read"),
    (MY, "SELECT a -- note\n FROM t", "read"),
    (PG, "SELECT a /* it's */ FROM t", "read"),
    # a secret's mask hides what follows it
    (PG, "SELECT a FROM t WHERE password=f(1)", "unknown"),
    # a function that has a schema, or that the list does not name
    (PG, "SELECT app.count(x) FROM t", "unknown"),
    (PG, "SELECT f(1)", "unknown"),
    (PG, "SELECT app.f(1)", "unknown"),
    # a schema that is not the database's own is the application's
    (PG, "SELECT pg_catalog.count(a) FROM t", "read"),
    (PG, "SELECT app.pg_catalog.count(a) FROM t", "unknown"),
    (MY, "SELECT pg_catalog.count(a) FROM t", "unknown"),
    # a reserved word names a function behind a schema; PostgreSQL's JOIN does without one too
    (PG, "SELECT room.join(5)", "unknown"),
    (PG, "SELECT app.values(1)", "unknown"),
    (PG, "SELECT app . exists (1)", "unknown"),
    (PG, "SELECT join(1)", "unknown"),
    (PG, "SELECT a FROM t WHERE a = join(1)", "unknown"),
    (PG, "SELECT a FROM join((1))", "unknown"),
    (PG, "SELECT a FROM t JOIN (SELECT b FROM u) AS x ON x.b = t.a", "read"),
    (PG, "SELECT a FROM t LEFT OUTER JOIN (u AS u_1 JOIN v ON v.b = u_1.b) ON v.a = t.a", "read"),
    (LITE, "SELECT a FROM t WHERE a = any(1)", "unknown"),
    # the functions that each database has itself
    (PG, "SELECT lower(a), upper(a), length(a), now(), current_timestamp FROM t", "read"),
    (MY, "SELECT lower(a), upper(a), length(a), now(), current_timestamp FROM t", "read"),
    (LITE, "SELECT lower(a), upper(a), length(a), current_timestamp FROM t", "read"),
    (LITE, "SELECT now()", "unknown"),
    (MY, "SELECT a FROM t WHERE a LIKE concat('%%', %s, '%%')", "read"),
    (LITE, "SELECT concat(a, b) FROM t", "unknown"),
    # the columns of a query that WITH names
    (PG, "WITH RECURSIVE r(a, b) AS (SELECT a, b FROM t) SELECT r.a FROM r", "read"),
    (PG, "WITH r(a) AS (SELECT f(a) FROM t) SELECT r.a FROM r", "unknown"),
    (PG, "SELECT recursive r(a)", "unknown"),
    (PG, "SELECT row_number() OVER (PARTITION BY a ORDER BY b) FROM t", "read"),
    (MY, "SELECT row_number() OVER (PARTITION BY a ORDER BY b) FROM t", "read"),
    (LITE, "SELECT row_number() OVER (PARTITION BY a ORDER BY b) FROM t", "read"),
    (PG, "SELECT a FROM t WHERE a = $1::INTEGER AND b = %(b)s::UUID", "read"),
    (PG, "SELECT a FROM t WHERE a = $1::mood", "unknown"),
    (PG, "SELECT CAST(a AS DATETIME) FROM t", "unknown"),
    (MY, "SELECT CAST(a AS DATETIME) FROM t", "read"),
    (PG, "SELECT nextval('s')", "unknown"),
    (PG, "SELECT setval('s', 5)", "unknown"),
    (PG, "SELECT pg_advisory_lock(1)", "unknown"),
    (PG, "SELECT a FROM t WHERE EXISTS (SELECT f(a))", "unknown"),
    (PG, "SELECT by(1)", "unknown"),
    (PG, "SELECT over(1)", "unknown"),
    (MY, "SELECT count (1)", "unknown"),
    (MY, "SELECT any(1)", "unknown"),
    # a cast or an operator that the application can define with a function
    (PG, "SELECT a::app.money2 FROM t", "unknown"),
    (PG, "SELECT CAST(a AS money2) FROM t", "unknown"),
    (PG, "SELECT a @@@ b FROM t", "unknown"),
    # locks and sequences
    (PG, "SELECT a FROM t FOR UPDATE", "unknown"),
    (PG, "SELECT a FROM t FOR NO KEY UPDATE SKIP LOCKED", "unknown"),
    (PG, "SELECT a FROM t FOR SHARE", "unknown"),
    (MY, "SELECT a FROM t LOCK IN SHARE MODE", "unknown"),
    (MY, "SELECT NEXT VALUE FOR s", "unknown"),
    # several statements, calls and commands
    (PG, "SELECT 1; SELECT f(1)", "unknown"),
    (PG, "CALL f(1)", "unknown"),
    (PG, "DO $$ BEGIN PERFORM f(); END $$", "unknown"),
    (PG, "COPY t FROM STDIN", "unknown"),
    (PG, "LOCK TABLE t", "unknown"),
    (PG, "EXPLAIN ANALYZE SELECT 1", "unknown"),
    (PG, "SET SESSION x = 1", "unknown"),
    (MY, "SET GLOBAL max_connections = 10", "unknown"),
    (MY, "SET PASSWORD = 'x'", "unknown"),
    (MY, "SELECT @a := 1", "unknown"),
    (LITE, "PRAGMA user_version = 5", "unknown"),
    (LITE, "ATTACH 'x.db' AS x", "unknown"),
    (PG, "", "unknown"),
    # the text of these databases is hidden whole
    (ORA, "SELECT 1 FROM dual", "unknown"),
    (ORA, "SELECT s.nextval FROM dual", "unknown"),
    (MS, "SELECT a FROM t WITH (UPDLOCK)", "unknown"),
    (MS, "EXEC f 1", "unknown"),
    # writes
    (PG, "INSERT INTO t VALUES (1)", "write"),
    (PG, 'INSERT INTO "T" ("a") VALUES (1)', "write"),
    (PG, "UPDATE t SET a = 1", "write"),
    (PG, "DELETE FROM t", "write"),
    (PG, "/* page */ DELETE FROM t", "write"),
    (PG, "MERGE INTO t USING u ON t.a = u.a WHEN MATCHED THEN DELETE", "write"),
    (PG, "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", "write"),
    (PG, "SELECT a INTO b FROM t", "write"),
    (PG, "TRUNCATE t", "write"),
    (PG, "CREATE TEMP TABLE x AS SELECT 1", "write"),
    (MY, "REPLACE INTO t VALUES (1)", "write"),
    (LITE, "INSERT OR REPLACE INTO t VALUES (1)", "write"),
    # reads
    (PG, "SELECT a, t.b FROM t WHERE a = 'x' AND b IN (1, 2, 3) ORDER BY a DESC LIMIT 5 OFFSET 2", "read"),
    (PG, "select count(*) from t;", "read"),
    (PG, "(SELECT 1) UNION (SELECT 2)", "read"),
    (PG, "WITH r AS (SELECT a FROM t) SELECT r.a FROM r", "read"),
    (PG, "SELECT CAST(a AS VARCHAR(10)), a::INTEGER FROM t", "read"),
    (PG, "SELECT sum(a) FILTER (WHERE a > 1) OVER (PARTITION BY b ORDER BY a) FROM t", "read"),
    (PG, "VALUES (1)", "read"),
    (PG, "SAVEPOINT sa_savepoint_1", "read"),
    (PG, "RELEASE SAVEPOINT sa_savepoint_1", "read"),
    (MY, "SELECT `order` FROM t WHERE `order` = 1", "read"),
    (LITE, "SELECT a FROM t WHERE a LIKE 'x%' ESCAPE '/' LIMIT ? OFFSET ?", "read"),
)


@pytest.mark.parametrize(
    ("name", "raw", "answer"), FORMS, ids=[f"{i}-{name}-{answer}" for i, (name, _, answer) in enumerate(FORMS)]
)
def test_each_statement_form_gets_the_answer_that_the_statement_proves(name: str, raw: str, answer: Answer) -> None:
    assert _evaluate([(name, raw)]) == [answer]


# ported: ReadOnlyCandidateTransactionTests.onlyAQueryOrSessionControlWithoutAWriteWordIsRead. Its ``set session
# x = 1`` is no read here: a rollback undoes a SET.
def test_only_a_query_or_transaction_control_without_a_write_word_is_read() -> None:
    reads = [
        "select * from tags",
        "  SELECT t.* FROM tags t WHERE t.updated_at > ?",
        "(select 1) union (select 2)",
        "with recent as (select * from tags) select * from recent",
        "values (1)",
        "/* page */ select * from tags",
        "-- audit\nselect 1",
        "savepoint s1",
        "select 1;",
    ]
    others = [
        "set session x = 1",
        "insert into tags values (1)",
        "update tags set label = ?",
        "delete from tags",
        "merge into tags using x on y",
        "select * from tags for update",
        "select * into backup from tags",
        "with moved as (delete from tags returning *) select * from moved",
        "{call record_view(?)}",
        "/* audit */ call record_view(?)",
        "/* unterminated select 1",
        "truncate table tags",
        "explain analyze select 1",
        "select nextval('tags_seq')",
        "select next value for tags_seq",
        "begin pkg.record_view(); end;",
        "select 1; call record_view(?)",
        "set x = 1; truncate table tags",
        "   ",
    ]
    answers = _evaluate([(PG, raw) for raw in (*reads, *others)])
    assert answers[: len(reads)] == ["read"] * len(reads)
    assert answers[len(reads) :] == ["unknown"] * len(others)


@pytest.mark.parametrize("options", [{"expose_values": "FULL"}, {"mask_secrets": False}], ids=["full", "unmasked"])
def test_no_statement_that_can_write_is_a_read_under_another_exposure(options: dict[str, Any]) -> None:
    cannot_prove = [(name, raw) for name, raw, answer in FORMS if answer != "read"]
    answers = _evaluate(cannot_prove, **options)
    assert [raw for (_, raw), answer in zip(cannot_prove, answers, strict=True) if answer == "read"] == []


# What a call, a lock or a write can look like. Each has the databases in which it is one.
EFFECTS: tuple[tuple[str, str], ...] = (
    ("do_write{gap}({arg})", "pg my lite"),
    ("app.do_write{gap}({arg})", "pg my"),
    ("app{gap}.{gap}do_write({arg})", "pg my"),
    ('"doWrite"{gap}({arg})', "pg lite"),
    ('app."doWrite"{gap}({arg})', "pg"),
    ('"app"."count"{gap}({arg})', "pg"),
    ("app.count({arg})", "pg my"),
    ("`doWrite`{gap}({arg})", "my lite"),
    ("`app`.`count`{gap}({arg})", "my"),
    ("[doWrite]{gap}({arg})", "lite"),
    ("count(do_write({arg}))", "pg my lite"),
    ("coalesce({arg}, do_write({arg}))", "pg my lite"),
    ("CASE WHEN 1 = 1 THEN do_write({arg}) END", "pg my lite"),
    ("(SELECT do_write({arg}))", "pg my lite"),
    ("({arg}) = ANY (SELECT do_write({arg}))", "pg my"),
    ("CAST(do_write({arg}) AS CHAR)", "pg my lite"),
    ("nextval({arg})", "pg my"),
    ("/*!40001 do_write({arg}) */ + 1", "my"),
    ("/*M! do_write({arg}) */ + 1", "my"),
    ("a # do_write({arg})", "pg"),
    ("password=do_write({arg})", "pg my lite"),
    ("app.join({arg})", "pg my"),
    ("app{gap}.{gap}values{gap}({arg})", "pg my"),
    ("app.exists({arg})", "pg my"),
    ("join{gap}({arg})", "pg"),
    ("any{gap}({arg})", "lite"),
    ("now{gap}({arg})", "lite"),
    ("{arg}::mood", "pg"),
    ("app.lower({arg})", "pg my"),
    ("`x'y`, do_write({arg}), `x'y`", "my lite"),
    ('"x\'y", do_write({arg}), "x\'y"', "pg lite"),
)
CONTEXTS = (
    "SELECT {before}, {x} FROM t WHERE a = {after}",
    "SELECT a FROM t WHERE b = {before} AND {x} IS NOT NULL OR c = {after}",
    "SELECT a FROM t JOIN u ON t.a = u.a AND {x} = {before} ORDER BY {after}",
    "WITH r AS (SELECT {before} AS a, {x} AS b) SELECT r.a FROM r WHERE r.b = {after}",
    "SELECT a FROM t WHERE a IN ({before}, {after}) GROUP BY a HAVING {x} > 1",
    "(SELECT {before}) UNION ALL (SELECT {x} FROM t WHERE a = {after})",
    "SELECT a FROM t WHERE a = {before} ORDER BY {x} LIMIT 1",
    "VALUES ({before}, {x}, {after})",
)
STATEMENTS = (  # the effect is the statement's, not an expression's
    ("SELECT a FROM t WHERE a = {before} FOR{gap} UPDATE", "pg my"),
    ("SELECT a FROM t WHERE a = {before} FOR{gap} SHARE", "pg my"),
    ("SELECT a FROM t WHERE a = {before} LOCK{gap} IN SHARE MODE", "my"),
    ("SELECT a FROM t WHERE a = {before} /*! FOR UPDATE */", "my"),
    ("SELECT a FROM t WHERE a = {before} /*!50000 LOCK IN SHARE MODE */", "my"),
    ("WITH d AS (DELETE{gap} FROM t WHERE a = {before} RETURNING a) SELECT a FROM d WHERE a = {after}", "pg"),
    ("WITH d AS (UPDATE{gap} t SET a = {before} RETURNING a) SELECT a FROM d", "pg"),
    ("WITH d AS (SELECT {before}) INSERT{gap} INTO t SELECT {after} FROM d", "pg lite"),
    ("SELECT {before} INTO{gap} u FROM t WHERE a = {after}", "pg"),
    ("SELECT {before} INTO{gap} OUTFILE {after} FROM t", "my"),
    ("SELECT {before}; DELETE{gap} FROM t WHERE a = {after}", "pg my lite"),
    ("CALL{gap} do_write({before}, {after})", "pg my"),
    ("MERGE{gap} INTO t USING u ON t.a = {before} WHEN MATCHED THEN DELETE", "pg"),
)
GAPS = ("", " ", "\n\t", "/**/", "/* ( */", "/* ' */", "-- '\n", "/* */ ", '/* " */', '-- ` "\n')
LITERALS = {
    "pg": ("1", "'x'", "'it''s'", "'--'", "'/*'", "'a\\'", "$$a'b$$", "$q$ ) $q$", "E'a\\'b'", "'('",
           "%(a)s", "$1", '"c"'),
    "my": ("1", "'x'", "'it''s'", "'a\\'b'", "'/*'", '"d\'q"', "'#'", "'('", "%s", "`c`", "0x1F", "_utf8'x'"),
    "lite": ("1", "'x'", "'it''s'", "'--'", "'a\\'", "'('", "?", ":a", '"c"', "[c]", "x'1F'"),
}  # fmt: skip
DATABASES = {"pg": PG, "my": MY, "lite": LITE}
GENERATED_EACH = 7_000
FIELD = re.compile(r"\{(before|after|gap|arg)\}", re.IGNORECASE)


def _cased(text: str, draw: random.Random) -> str:
    """Another case for the SQL words and names; a quoted name and a literal keep theirs."""
    return draw.choice((str, str.upper, str.lower, lambda t: "".join(draw.choice((c, c.swapcase())) for c in t)))(text)


def _generated(database: str) -> list[str]:
    draw = random.Random(f"readonly-{database}")  # a fixed seed: the same statements on every run
    effects = [text for text, where in EFFECTS if database in where.split()]
    whole = [text for text, where in STATEMENTS if database in where.split()]
    literals = LITERALS[database]
    out: dict[str, None] = {}
    while len(out) < GENERATED_EACH:
        parts = {
            "before": draw.choice(literals), "after": draw.choice(literals), "gap": draw.choice(GAPS),
            "arg": draw.choice(literals),
        }  # fmt: skip
        if draw.random() < 0.3:
            text = _cased(draw.choice(whole), draw)
        else:
            text = _cased(draw.choice(CONTEXTS), draw).replace("{X}", "{x}")
            text = text.replace("{x}", _cased(draw.choice(effects), draw))
        text = FIELD.sub(lambda match, parts=parts: parts[match[1].lower()], text)
        out[text] = None
    return list(out)


@pytest.mark.parametrize("database", DATABASES)
def test_no_generated_statement_with_a_write_or_a_call_is_a_read(database: str) -> None:
    raw = _generated(database)
    answers = _evaluate([(DATABASES[database], text) for text in raw])
    assert len(set(raw)) == GENERATED_EACH
    assert [text for text, answer in zip(raw, answers, strict=True) if answer == "read"] == []


def _selects() -> list[Any]:
    """Reads as SQLAlchemy writes them: the classifier that rejects everything reports nothing."""
    meta = sa.MetaData()
    tag = sa.Table("tag", meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String))
    link = sa.Table("link", meta, sa.Column("id", sa.Integer), sa.Column("tag_id", sa.ForeignKey("tag.id")))
    recent = sa.select(tag).where(tag.c.id > 5).cte("recent")
    return [
        sa.select(tag),
        sa.select(tag).where(tag.c.id == 5, tag.c.name.like("a%")),
        sa.select(tag).where(tag.c.id.in_([1, 2])).order_by(tag.c.name.desc()).limit(5).offset(2),
        sa.select(tag.c.name, sa.func.count(link.c.id)).join(link).group_by(tag.c.name).having(sa.func.count() > 1),
        sa.select(tag).where(sa.exists().where(link.c.tag_id == tag.c.id)),
        sa.select(tag.c.id).distinct().where(tag.c.name.is_(None) | (tag.c.id != 3)),
        sa.select(sa.case((tag.c.id == 1, "a"), else_="b").label("kind")),
        sa.select(sa.cast(tag.c.id, sa.String(10))),
        sa.union_all(sa.select(tag.c.id), sa.select(link.c.id)),
        sa.select(recent.c.id).where(recent.c.name == "x"),
        sa.select(sa.func.sum(tag.c.id).over(partition_by=tag.c.name, order_by=tag.c.id)),
        sa.select(sa.func.coalesce(tag.c.name, "x"), tag.c.id + 1),
    ]


@pytest.mark.parametrize(
    ("name", "dialect"),
    [
        (PG, postgresql.psycopg.dialect()),
        (PG, postgresql.asyncpg.dialect()),
        (MY, mysql.pymysql.dialect()),
        (LITE, sqlite.pysqlite.dialect()),
    ],
    ids=["psycopg", "asyncpg", "pymysql", "pysqlite"],
)
def test_the_selects_that_sqlalchemy_writes_stay_reads(name: str, dialect: Any) -> None:
    raw = [str(select.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})) for select in _selects()]
    answers = _evaluate([(name, text) for text in raw])
    assert [text for text, answer in zip(raw, answers, strict=True) if answer != "read"] == []
