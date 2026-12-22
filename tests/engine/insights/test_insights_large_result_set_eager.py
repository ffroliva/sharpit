"""``large-result-set`` beside the statements SQLAlchemy's ``selectinload`` really emits."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tests.engine.insights.test_insights_large_result_set import Run, _select

from sharpit.engine.collectors.insights.sql_readability import read_statement

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")


class Base(orm.DeclarativeBase):
    pass


class Parent(Base):
    __tablename__ = "parent"
    id = sa.Column(sa.Integer, primary_key=True)
    children = orm.relationship("Child")


class Child(Base):
    __tablename__ = "child"
    id = sa.Column(sa.Integer, primary_key=True)
    parent_id = sa.Column(sa.ForeignKey("parent.id"))
    kind = sa.Column(sa.String)


class Node(Base):
    __tablename__ = "node"
    id = sa.Column(sa.Integer, primary_key=True)
    parent_id = sa.Column(sa.ForeignKey("node.id"))
    children = orm.relationship("Node")


def _emitted(*queries: Any) -> list[str]:
    """The texts the queries send to the database, eager loads included."""
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with orm.Session(engine) as session:
        session.add_all([Parent(id=i, children=[Child(kind="a")]) for i in range(1, 4)])
        session.add_all([Node(id=i, children=[Node()]) for i in (10, 20, 30)])
        session.commit()
        texts: list[str] = []
        sa.event.listen(engine, "before_cursor_execute", lambda *args: texts.append(args[2]))
        for query in queries:
            session.scalars(query).all()
    engine.dispose()
    return texts


EAGER: dict[str, Callable[[], Any]] = {
    "any": lambda: sa.select(Parent).where(Parent.children.any(Child.kind == "a")),
    "join": lambda: sa.select(Parent).join(Parent.children).distinct(),
    "self-referential": lambda: sa.select(Node).where(Node.parent_id.is_(None)),
}


@pytest.mark.parametrize("name", EAGER)
def test_an_eager_load_after_a_page_is_no_companion_scan(name: str) -> None:
    model = Node if name == "self-referential" else Parent
    page, load = _emitted(EAGER[name]().options(orm.selectinload(model.children)).order_by(model.id).limit(20))
    run = Run()
    for _ in range(2):
        run.request("/api/parents", _select(page, 20), _select(load, 120))
    assert run.check()["eligibleRequests"] == 2
    assert run.observations() == []


@pytest.mark.parametrize(
    "extra", [(), (Child.kind.in_(["a", "b"]),)], ids=["one-owner", "an-in-list-after-another-condition"]
)
def test_an_unlimited_read_of_the_paged_table_is_still_a_companion_scan(extra: tuple[Any, ...]) -> None:
    owned = sa.select(Child).where(Child.parent_id == 1, *extra)
    page, scan = _emitted(owned.order_by(Child.id).limit(20), owned)
    run = Run()
    for _ in range(2):
        run.request("/api/children", _select(page, 20), _select(scan, 180))
    assert "alongside a bounded 20-row page query" in run.only()["sentence"]


DIALECTS = ["postgresql+psycopg", "postgresql+asyncpg", "mysql+pymysql", "sqlite", "oracle", "mssql"]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("key", ["one-column", "composite"])
def test_a_key_list_in_any_placeholder_style_is_no_companion_scan(dialect: str, key: str) -> None:
    target = sa.engine.url.make_url(f"{dialect}://").get_dialect()()
    column = Child.parent_id if key == "one-column" else sa.tuple_(Child.parent_id, Child.id)
    keys: list[Any] = [1, 2] if key == "one-column" else [(1, 1), (2, 2)]
    owned = sa.select(Child).where(Child.kind == "a").order_by(Child.id).limit(20)
    load = sa.select(Child).where(column.in_(keys))
    texts = [str(q.compile(dialect=target, compile_kwargs={"render_postcompile": True})) for q in (owned, load)]
    run = Run()
    for _ in range(2):
        run.request("/api/children", _select(texts[0], 20), _select(texts[1], 180))
    assert run.check()["eligibleRequests"] == 2
    assert run.observations() == []


def test_statements_above_1024_distinct_texts_are_parsed_once() -> None:
    texts = [f"select name_{i} from villain" for i in range(5_000)]
    read_statement.cache_clear()
    for text in texts * 2:
        read_statement(text)
    assert read_statement.cache_info().hits == len(texts)
