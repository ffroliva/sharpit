"""Which of the statements that SQLAlchemy's ORM sends for ordinary queries ``statement_effect`` proves to be reads.

The queries run on SQLite, a listener keeps each statement they execute, the second one of a ``selectinload`` too, and
each is compiled as the drivers of PostgreSQL, MySQL and SQLite get it. ``NOT_PROVED`` names every one that stays
unknown, with the part that is not on the lists, so the reach of the check cannot shrink or grow unseen.
"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from sqlalchemy import orm  # noqa: E402
from sqlalchemy.dialects import mysql, postgresql, sqlite  # noqa: E402

from sharpit.engine.sqltext import Dialect  # noqa: E402
from sharpit.engine.sqltext.effect import statement_effect  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

DRIVERS: dict[str, tuple[Dialect, Any]] = {
    "psycopg": (Dialect.POSTGRESQL, postgresql.psycopg.dialect()),
    "asyncpg": (Dialect.POSTGRESQL, postgresql.asyncpg.dialect()),
    "pymysql": (Dialect.MYSQL_FAMILY, mysql.pymysql.dialect()),
    "pysqlite": (Dialect.SQLITE, sqlite.pysqlite.dialect()),
}


class Base(orm.DeclarativeBase):
    pass


class Status(enum.Enum):
    NEW = "new"
    DONE = "done"


tagged = sa.Table(
    "tagged",
    Base.metadata,
    sa.Column("post_id", sa.ForeignKey("post.id"), primary_key=True),
    sa.Column("tag_id", sa.ForeignKey("tag.id"), primary_key=True),
)


class Tag(Base):
    __tablename__ = "tag"
    id: orm.Mapped[int] = orm.mapped_column(primary_key=True)
    label: orm.Mapped[str] = orm.mapped_column(sa.String(50))


class User(Base):
    __tablename__ = "user"
    id: orm.Mapped[int] = orm.mapped_column(primary_key=True)
    email: orm.Mapped[str] = orm.mapped_column(sa.String(50))
    posts: orm.Mapped[list[Post]] = orm.relationship(back_populates="author")


class Post(Base):
    __tablename__ = "post"
    id: orm.Mapped[int] = orm.mapped_column(primary_key=True)
    title: orm.Mapped[str] = orm.mapped_column(sa.String(50))
    order: orm.Mapped[int]
    status: orm.Mapped[Status] = orm.mapped_column(sa.Enum(Status, name="status"))
    created_at: orm.Mapped[dt.datetime]
    data: orm.Mapped[dict[str, Any]] = orm.mapped_column(sa.JSON)
    parent_id: orm.Mapped[int | None] = orm.mapped_column(sa.ForeignKey("post.id"))
    author_id: orm.Mapped[int] = orm.mapped_column(sa.ForeignKey("user.id"))
    author: orm.Mapped[User] = orm.relationship(back_populates="posts")
    tags: orm.Mapped[list[Tag]] = orm.relationship(secondary=tagged)


def _recursive() -> Any:
    tree = sa.select(Post.id, Post.parent_id).where(Post.id == 1).cte("tree", recursive=True)
    return sa.select(tree.union_all(sa.select(Post.id, Post.parent_id).join(tree, Post.parent_id == tree.c.id)))


def _recent() -> Any:
    recent = sa.select(Post.id, Post.title).where(Post.id > 5).cte("recent")
    return sa.select(recent.c.title).where(recent.c.id < 9)


QUERIES: dict[str, Callable[[], Any]] = {
    "select": lambda: sa.select(Post),
    "current user by key": lambda: sa.select(User).where(User.id == 1),
    "columns": lambda: sa.select(Post.id, Post.title).where(Post.title == "x", Post.order > 2),
    "join": lambda: sa.select(Post).join(Post.author).where(User.email == "x"),
    "outer join": lambda: sa.select(User.id, Post.id).outerjoin(User.posts),
    "joinedload": lambda: sa.select(Post).options(orm.joinedload(Post.author)),
    "joinedload of a collection": lambda: sa.select(Post).options(orm.joinedload(Post.tags)),
    "joinedload of a page": lambda: sa.select(Post).options(orm.joinedload(Post.tags)).order_by(Post.id).limit(5),
    "selectinload": lambda: sa.select(User).options(orm.selectinload(User.posts)),
    "selectinload through a table": lambda: sa.select(Post).options(orm.selectinload(Post.tags)),
    "page": lambda: sa.select(Post).order_by(Post.created_at.desc(), Post.id).limit(20).offset(40),
    "count": lambda: sa.select(sa.func.count()).select_from(Post),
    "count of a filter": lambda: sa.select(sa.func.count()).select_from(
        sa.select(Post.id).where(Post.id > 1).subquery()
    ),
    "exists": lambda: sa.select(sa.exists().where(Post.author_id == 1)),
    "any": lambda: sa.select(User).where(User.posts.any(Post.title == "x")),
    "in": lambda: sa.select(Post).where(Post.id.in_([1, 2, 3])),
    "like": lambda: sa.select(Post).where(Post.title.like("a%"), Post.title.contains("b")),
    "ilike": lambda: sa.select(Post).where(Post.title.ilike("a%")),
    "lower": lambda: sa.select(User).where(sa.func.lower(User.email) == "x"),
    "now": lambda: sa.select(Post).where(Post.created_at < sa.func.now()),
    "datetime": lambda: sa.select(Post).where(Post.created_at >= dt.datetime(2026, 1, 1)),
    "enum": lambda: sa.select(Post).where(Post.status == Status.NEW),
    "json": lambda: sa.select(Post.id).where(Post.data["kind"].as_string() == "x"),
    "cte": _recent,
    "recursive cte": _recursive,
    "group": lambda: (
        sa.select(Post.author_id, sa.func.count(Post.id)).group_by(Post.author_id).having(sa.func.count() > 1)
    ),
    "distinct": lambda: sa.select(Post.title).distinct(),
    "row_number": lambda: sa.select(
        Post.id, sa.func.row_number().over(partition_by=Post.author_id, order_by=Post.created_at)
    ),
    "union": lambda: sa.union_all(sa.select(Post.id), sa.select(User.id)),
    "scalar subquery": lambda: sa.select(
        User.id, sa.select(sa.func.max(Post.id)).where(Post.author_id == User.id).scalar_subquery()
    ),
    "cast": lambda: sa.select(sa.cast(Post.id, sa.String(10))),
    "case": lambda: sa.select(sa.case((Post.order > 1, "a"), else_="b")),
}
CREATES_A_TYPE = "a cast to a type of the application, whose input function is not the database's own"
JSON_FUNCTION = "a JSON function"
NOT_PROVED: dict[str, dict[str, str]] = {
    "enum": {"asyncpg": CREATES_A_TYPE},
    "json": {"pymysql": JSON_FUNCTION, "pysqlite": JSON_FUNCTION},
}


@pytest.fixture(scope="module")
def executed() -> Iterator[dict[str, list[Any]]]:
    """The clause elements that each query of ``QUERIES`` executes, by its name."""
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with orm.Session(engine) as seed:
        user = User(email="a")
        seed.add(
            Post(
                title="t", order=1, status=Status.NEW, created_at=dt.datetime(2026, 1, 1), data={}, author=user,
                tags=[Tag(label="l")],
            )
        )  # fmt: skip
        seed.commit()
    seen: list[Any] = []

    def keep(_connection: Any, element: Any, multiparams: Any, params: Any, _options: Any) -> None:
        seen.append(element.params({**params, **(multiparams[0] if multiparams else {})}))

    found: dict[str, list[Any]] = {}
    sa.event.listen(engine, "before_execute", keep)
    with orm.Session(engine) as session:
        for name, query in QUERIES.items():
            session.expunge_all()
            seen.clear()
            session.execute(query()).unique().all()
            found[name] = list(seen)
    engine.dispose()
    yield found


def _sent(element: Any, driver: str) -> str:
    return str(element.compile(dialect=DRIVERS[driver][1], compile_kwargs={"render_postcompile": True}))


@pytest.mark.parametrize("driver", DRIVERS)
def test_the_statements_of_ordinary_queries_are_reads_but_for_the_ones_named_here(
    driver: str, executed: dict[str, list[Any]]
) -> None:
    dialect = DRIVERS[driver][0]
    unknown = {
        name: [text for element in elements if statement_effect(text := _sent(element, driver), dialect) != "read"]
        for name, elements in executed.items()
    }
    assert {name for name, texts in unknown.items() if texts} == {
        name for name, drivers in NOT_PROVED.items() if driver in drivers
    }, unknown


def test_a_loader_sends_its_second_statement(executed: dict[str, list[Any]]) -> None:
    assert len(executed["selectinload"]) == 2
    assert len(executed["selectinload through a table"]) == 2


@pytest.mark.parametrize("driver", ["psycopg", "asyncpg", "pymysql"])
def test_a_locking_query_and_the_writes_of_a_unit_of_work_are_no_reads(driver: str) -> None:
    dialect = DRIVERS[driver][0]
    assert statement_effect(_sent(sa.select(Post).with_for_update(), driver), dialect) == "unknown"
    for write in (sa.insert(User), sa.update(User).values(email="x"), sa.delete(User)):
        assert statement_effect(_sent(write, driver), dialect) == "write"
