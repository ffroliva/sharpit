"""``large-result-set`` beside the statements SQLAlchemy's ``selectinload`` really emits."""

from __future__ import annotations

import enum
import functools
import time
import tracemalloc
from typing import Any

import pytest
from tests.engine.insights.test_insights_large_result_set import Run, _select

from sharpit.engine.collectors.insights import sql_readability
from sharpit.engine.collectors.insights.kinds import large_result_set
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")


class Base(orm.DeclarativeBase):
    pass


class Grade(enum.Enum):
    LOW = "low"
    HIGH = "high"


tagged = sa.Table(
    "tagged",
    Base.metadata,
    sa.Column("parent_id", sa.ForeignKey("parent.id")),
    sa.Column("tag_id", sa.ForeignKey("tag.id")),
)


class Tag(Base):
    __tablename__ = "tag"
    id = sa.Column(sa.Integer, primary_key=True)


class Parent(Base):
    __tablename__ = "parent"
    id = sa.Column(sa.Integer, primary_key=True)
    children = orm.relationship("Child", back_populates="parent")
    tags = orm.relationship(Tag, secondary=tagged)
    a_children = orm.relationship(
        "Child", primaryjoin="and_(Parent.id == Child.parent_id, Child.kind == 'a')", viewonly=True
    )


class Child(Base):
    __tablename__ = "child"
    id = sa.Column(sa.Integer, primary_key=True)
    parent_id = sa.Column(sa.ForeignKey("parent.id"))
    kind = sa.Column(sa.String)
    parent = orm.relationship(Parent, back_populates="children")


class Node(Base):
    __tablename__ = "node"
    id = sa.Column(sa.Integer, primary_key=True)
    parent_id = sa.Column(sa.ForeignKey("node.id"))
    children = orm.relationship("Node")


class Purchase(Base):
    __tablename__ = "purchase"
    shop = sa.Column(sa.Integer, primary_key=True)
    serial = sa.Column(sa.Integer, primary_key=True)
    lines = orm.relationship("Line")


class Line(Base):
    __tablename__ = "line"
    id = sa.Column(sa.Integer, primary_key=True)
    shop = sa.Column(sa.Integer)
    serial = sa.Column(sa.Integer)
    __table_args__ = (sa.ForeignKeyConstraint(["shop", "serial"], ["purchase.shop", "purchase.serial"]),)


class Scale(Base):
    __tablename__ = "scale"
    grade = sa.Column(sa.Enum(Grade), primary_key=True)
    marks = orm.relationship("Mark")


class Mark(Base):
    __tablename__ = "mark"
    id = sa.Column(sa.Integer, primary_key=True)
    grade = sa.Column(sa.ForeignKey("scale.grade"))


class Company(Base):
    __tablename__ = "company"
    id = sa.Column(sa.Integer, primary_key=True)
    staff = orm.relationship("Employee")
    managers = orm.relationship("Manager", viewonly=True)


class Employee(Base):
    __tablename__ = "employee"
    id = sa.Column(sa.Integer, primary_key=True)
    company_id = sa.Column(sa.ForeignKey("company.id"))
    role = sa.Column(sa.String)
    __mapper_args__ = {"polymorphic_on": role, "polymorphic_identity": "employee"}


class Manager(Employee):
    __tablename__ = "manager"
    id = sa.Column(sa.ForeignKey("employee.id"), primary_key=True)
    level = sa.Column(sa.Integer)
    __mapper_args__ = {"polymorphic_identity": "manager"}


def _rows() -> list[Any]:
    tag = Tag(id=1)
    return [
        *(Parent(id=i, tags=[tag], children=[Child(kind="a")]) for i in (1, 2)),
        *(Node(id=i, children=[Node()]) for i in (10, 20)),
        *(Purchase(shop=1, serial=i, lines=[Line()]) for i in (1, 2)),
        *(Scale(grade=grade, marks=[Mark()]) for grade in Grade),
        Company(id=1, staff=[Manager(level=i) for i in (1, 2)]),
    ]


# the query, and the model whose table the page reads too
EAGER: dict[str, tuple[Any, Any]] = {
    "one-to-many": (sa.select(Parent).options(orm.selectinload(Parent.children)), Child),
    "many-to-many": (sa.select(Parent).options(orm.selectinload(Parent.tags)), Tag),
    "self-referential": (sa.select(Node).options(orm.selectinload(Node.children)), Node),
    "composite-key": (sa.select(Purchase).options(orm.selectinload(Purchase.lines)), Line),
    "enum-key": (sa.select(Scale).options(orm.selectinload(Scale.marks)), Mark),
    "relationship-criteria": (sa.select(Parent).options(orm.selectinload(Parent.a_children)), Child),
    "many-to-one": (sa.select(Child).options(orm.selectinload(Child.parent)), Parent),
    "inherited-target": (sa.select(Company).options(orm.selectinload(Company.staff)), Employee),
    "joined-table-target": (sa.select(Company).options(orm.selectinload(Company.managers)), Manager),
    "nested-joined-load": (
        sa.select(Parent).options(orm.selectinload(Parent.children).joinedload(Child.parent)),
        Child,
    ),
    "selectin-polymorphic": (sa.select(Employee).options(orm.selectin_polymorphic(Employee, [Manager])), Employee),
}
DIALECTS = ["sqlite", "postgresql+psycopg", "postgresql+asyncpg", "mysql+pymysql", "oracle", "mssql"]


def _sent(query: Any, event: str) -> list[Any]:
    """What ``event`` is called with for each statement the query sends after its own: its eager load."""
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sent: list[Any] = []
    with orm.Session(engine) as session:
        session.add_all(_rows())
        session.commit()
        session.expunge_all()
        sa.event.listen(engine, event, lambda *args: sent.append(args))
        session.scalars(query).unique().all()
    engine.dispose()
    return sent[1:]


@functools.cache
def _load(name: str) -> tuple[Any, dict[str, Any]]:
    """The eager load of ``EAGER[name]`` before it is compiled, and its parameters."""
    ((_, statement, _, parameters, _),) = _sent(EAGER[name][0], "before_execute")
    return statement, parameters


def _text(statement: Any, dialect: str = "sqlite") -> str:
    target = sa.engine.url.make_url(f"{dialect}://").get_dialect()()
    return str(statement.compile(dialect=target, compile_kwargs={"render_postcompile": True}))


def _page(model: Any, dialect: str = "sqlite") -> str:
    return _text(sa.select(model).order_by(model.id).limit(20), dialect)


def _beside_a_page(page: str, read: str) -> Run:
    run = Run()
    for _ in range(2):
        run.request("/api/rows", _select(page, 20), _select(read, 180))
    return run


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("name", [name for name in EAGER if name != "selectin-polymorphic"])
def test_an_eager_load_by_keys_is_no_companion_scan(name: str, dialect: str) -> None:
    load, parameters = _load(name)
    run = _beside_a_page(_page(EAGER[name][1], dialect), _text(load.params(parameters), dialect))
    assert run.check()["eligibleRequests"] == 2
    assert run.observations() == []


CRITERIA = {
    "with_loader_criteria": (orm.selectinload(Parent.children), orm.with_loader_criteria(Child, Child.kind == "a")),
    "and_": (orm.selectinload(Parent.children.and_(Child.kind == "a")),),
}


@pytest.mark.parametrize("name", CRITERIA)
def test_an_eager_load_with_loader_criteria_is_no_companion_scan(name: str) -> None:
    """Read as sent: SQLAlchemy 2.0 cannot set the parameters of a statement that holds such an option."""
    ((_, _, load, *_),) = _sent(sa.select(Parent).options(*CRITERIA[name]), "before_cursor_execute")
    assert _beside_a_page(_page(Child), load).observations() == []


def test_a_composite_key_selected_under_labels_is_no_companion_scan() -> None:
    """SQLAlchemy 2.0 labels each column it selects."""
    columns = "line.shop AS line_shop, line.serial AS line_serial, line.id AS line_id"
    load = f"SELECT {columns} FROM line WHERE (line.shop, line.serial) IN ((?, ?), (?, ?))"
    assert _beside_a_page(_page(Line), load).observations() == []


def test_an_eager_load_by_a_quoted_key_is_still_a_companion_scan() -> None:
    """Its name is masked, so the text does not say that the selected and the filtered column are the same."""
    load = _text(sa.select(sa.column("parentId"), Child.id).where(sa.column("parentId").in_([1, 2])))
    assert "alongside a bounded 20-row page query" in _beside_a_page(_page(Child), load).only()["sentence"]


def test_a_selectin_polymorphic_load_is_still_a_companion_scan() -> None:
    """It selects the subclass key first and filters on the base class key."""
    load, parameters = _load("selectin-polymorphic")
    run = _beside_a_page(_page(Employee), _text(load.params(parameters)))
    assert "alongside a bounded 20-row page query" in run.only()["sentence"]


KEYS = Child.parent_id.in_([1, 2])
BY_KEY = sa.select(Child.parent_id, Child.id)
PICKED = sa.select(Child.parent_id).where(KEYS).cte("picked")
LISTED: dict[str, Any] = {
    "status-filter": sa.select(Child).where(Child.kind.in_(["a", "b"])),
    "one-owner": sa.select(Child).where(Child.parent_id == 1),
    "key-list-after-another-condition": BY_KEY.where(Child.kind == "a", KEYS),
    "key-list-in-a-cte": BY_KEY.join(PICKED, PICKED.c.parent_id == Child.id),
    "key-list-in-a-scalar-subquery": BY_KEY.add_columns(sa.select(sa.func.max(Child.id)).where(KEYS).scalar_subquery()),
    "or-after-the-key-list": BY_KEY.where(sa.or_(KEYS, Child.kind == "a")),
    "or-after-an-and": BY_KEY.where(sa.or_(sa.and_(KEYS, Child.kind == "a"), Child.id == 1)),
    "union-with-every-row": sa.union_all(BY_KEY.where(KEYS), BY_KEY),
    "not-in": BY_KEY.where(Child.parent_id.not_in([1, 2])),
    "in-a-subquery": BY_KEY.where(Child.parent_id.in_(sa.select(Parent.id))),
    "composite-key-in-another-order": BY_KEY.where(sa.tuple_(Child.id, Child.parent_id).in_([(1, 1), (2, 2)])),
    "composite-key-half-selected": sa.select(Child.parent_id, Child.kind).where(
        sa.tuple_(Child.parent_id, Child.id).in_([(1, 1), (2, 2)])
    ),
}


@pytest.mark.parametrize("name", LISTED)
def test_an_unlimited_read_of_the_paged_table_is_still_a_companion_scan(name: str) -> None:
    run = _beside_a_page(_page(Child), _text(LISTED[name]))
    assert "alongside a bounded 20-row page query" in run.only()["sentence"]


def test_a_where_without_a_condition_is_still_a_companion_scan() -> None:
    run = _beside_a_page(_page(Child), "select parent_id from child where")
    assert "alongside a bounded 20-row page query" in run.only()["sentence"]


def test_a_negated_key_list_is_still_a_companion_scan() -> None:
    read = "select child.parent_id from child where child.parent_id in (?, ?) is not true"
    assert "alongside a bounded 20-row page query" in _beside_a_page(_page(Child), read).only()["sentence"]


@pytest.mark.parametrize("spaces", [19_900, 20_000])
def test_a_key_list_of_whitespace_is_read_in_linear_time(spaces: int) -> None:
    run = _beside_a_page(_page(Child), "select 1")
    page, _, *_ = run.journal.records("sql")
    hostile = page | {"rowCount": 180, "sql": f"select parent_id from child where parent_id in ({' ' * spaces}x)"}
    snapshot = Snapshot({}, {"http": run.journal.records("http"), "sql": (page, hostile)})
    started = time.process_time()
    large_result_set.evaluate(snapshot)
    assert time.process_time() - started < 1


def test_statements_above_1024_distinct_texts_are_parsed_once() -> None:
    texts = [f"select name_{i} from villain" for i in range(5_000)]
    read_statement.cache_clear()
    for text in texts * 2:
        read_statement(text)
    assert read_statement.cache_info().hits == len(texts)


def test_a_parsed_statement_holds_no_second_copy_of_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sql_readability, "stable_hash", lambda _: "0123456789")  # slow, with a cache of its own
    texts = [f"select name_{i}, {'a, ' * 5_000} b from villain" for i in range(200)]
    read_statement.cache_clear()
    tracemalloc.start()
    try:
        for text in texts:
            read_statement(text)
        grown, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        read_statement.cache_clear()
    assert grown < sum(map(len, texts)) / 2
