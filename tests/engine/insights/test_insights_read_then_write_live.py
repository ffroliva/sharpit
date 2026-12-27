"""Read-then-write updates and repeated SELECTs over a real install: every event comes from sharpit's own producers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy
KIND = "split-transaction-writes"


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customer"
    id: Mapped[int] = mapped_column(primary_key=True)
    balance: Mapped[int] = mapped_column(sa.CheckConstraint("balance < 1000"))


class Order(Base):
    __tablename__ = "order"  # a reserved word: SQLAlchemy quotes it, and the journal masks a quoted name
    id: Mapped[int] = mapped_column(primary_key=True)
    balance: Mapped[int]


class Account(Base):
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(primary_key=True)
    password: Mapped[str]


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _engine() -> Any:
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Customer(id=1, balance=1), Order(id=1, balance=1), Account(id=1, password="x")])
        session.commit()
    return engine


def _report(work: Callable[[], None], engines: list[Any], *, times: int = 3) -> tuple[dict[str, Any], Any]:
    """The insights report after ``times`` requests of ``POST /work``, and its journal."""
    app = FastAPI()

    @app.post("/work")
    def endpoint() -> dict[str, bool]:
        work()
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False, engines=engines)
    client: Any = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    try:
        for _ in range(times):
            assert client.post("/work").status_code == 200
        service = insights_service(handle.context)
        report = service.report()
        for row in report["observations"]:
            row["rows"] = [r["cells"] for r in service.insight(str(row["id"]))["rows"]]
        return report, handle.context.capture.journal
    finally:
        handle.uninstall_capture()
        for engine in engines:
            engine.dispose()


def _rows(report: dict[str, Any], kind: str = KIND) -> list[dict[str, Any]]:
    return [row for row in report["observations"] if row["kind"] == kind]


def _read_then_write(read: Any, write: Any, model: Any = Customer, *, commit_read: bool = True) -> None:
    with Session(read, expire_on_commit=False) as session:
        balance = session.scalars(sa.select(model.balance).where(model.id == 1)).one()
        if commit_read:
            session.commit()
    with Session(write) as session:
        session.execute(sa.update(model).where(model.id == 1).values(balance=balance + 1))
        session.commit()


def test_a_read_session_closed_without_a_commit_still_counts_as_the_read() -> None:
    engine = _engine()
    report, journal = _report(lambda: _read_then_write(engine, engine, commit_read=False), [engine])
    assert [event["rolledBack"] for event in journal.records("transaction")][:2] == [True, False]
    rows = _rows(report)
    assert len(rows) == 1
    assert "read `customer` in one transaction" in rows[0]["sentence"]


def test_a_retry_after_a_failed_write_is_not_a_read_then_write() -> None:
    engine = _engine()
    refused = sa.update(Customer).values(balance=5000)

    def work() -> None:
        with Session(engine) as session:
            session.scalars(sa.select(Customer.balance)).all()
            with pytest.raises(sa.exc.IntegrityError):
                session.execute(refused)
        with Session(engine) as session:
            session.scalars(sa.select(Customer.balance)).all()
            session.execute(sa.update(Customer).values(balance=5))
            session.commit()

    report, _ = _report(work, [engine])
    assert _rows(report) == []


def test_a_table_whose_quoted_name_is_masked_is_reported_as_not_judged() -> None:
    engine = _engine()
    report, journal = _report(lambda: _read_then_write(engine, engine, Order), [engine])
    assert str(journal.records("sql")[1]["sql"]).startswith("UPDATE ? SET")
    assert _rows(report) == []
    check = next(c for c in report["checks"] if c["kind"] == KIND)
    assert (
        "3 requests read and then updated tables whose quoted names are masked, so read-then-write was not judged "
        "for them."
    ) in str(check["reason"])


def test_a_schema_name_before_a_masked_table_name_is_not_taken_for_the_table() -> None:
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(sa.text('create table "a" (id integer)'))
        conn.execute(sa.text('create table "b" (id integer)'))

    def work() -> None:
        with engine.begin() as conn:
            conn.execute(sa.text('select id from main."a" where id = 1')).all()
        with engine.begin() as conn:
            conn.execute(sa.text('delete from main."b" where id = 1'))

    report, _ = _report(work, [engine])
    assert _rows(report) == []


def test_two_databases_with_a_table_of_the_same_name_are_not_claimed_to_be_one_table() -> None:
    reporting, primary = _engine(), _engine()
    report, journal = _report(lambda: _read_then_write(reporting, primary), [reporting, primary])
    assert {event["dataSource"] for event in journal.records("sql")} == {None}
    (row,) = _rows(report)
    assert row["sentence"] == (
        "`POST /work` read `customer` in one transaction and updated a table with the same name in a second "
        "transaction in 3 of 3 requests that wrote; if both are one table, concurrent work can overwrite changes "
        "between the two transactions."
    )
    assert (
        "The data source of these statements is not recorded, so tables with the same name in two databases are not "
        "told apart."
    ) in row["limitations"]


def test_the_advice_uses_sqlalchemy_terms_and_names_the_guards_it_does_not_see() -> None:
    engine = _engine()
    report, _ = _report(lambda: _read_then_write(engine, engine), [engine])
    (row,) = _rows(report)
    advice = " ".join([*row["whatToCheck"], *row["limitations"]])
    assert [term for term in ("@Version", "@Transactional", "JPA") if term in advice] == []
    assert "`version_id_col`" in row["whatToCheck"][0]
    assert "`with_for_update()`" in row["whatToCheck"][0]
    assert (
        "Boundaries are matched by monotonic time and thread name. A version column (`version_id_col`) or an update "
        "computed in the database, such as `SET balance = balance + 1`, can already prevent a lost update; neither "
        "is detected here."
    ) in row["limitations"]


def test_a_secret_looking_column_does_not_cut_off_the_write_half_of_a_row() -> None:
    engine = _engine()

    def work() -> None:
        with Session(engine) as session:
            session.execute(sa.select(Account.id).where(Account.password == "x")).all()
            session.commit()
        with Session(engine) as session:
            session.execute(sa.update(Account).where(Account.id == 1).values(id=1))
            session.commit()

    report, _ = _report(work, [engine])
    (row,) = _rows(report)
    assert "; boundary 2 wrote `UPDATE account SET id=? WHERE account.id = ?`" in row["rows"][0][2]


def test_a_secret_looking_call_site_does_not_cut_off_the_batching_advice() -> None:
    engine = _engine()

    def load_token(session: Session) -> None:
        for key in range(5):
            session.execute(sa.select(Customer.balance).where(Customer.id == key)).all()

    def work() -> None:
        with Session(engine) as session:
            load_token(session)

    report, _ = _report(work, [engine])
    (row,) = _rows(report, "repeated-selects")
    assert "load_token" in row["rows"][0][3] or "******" in row["rows"][0][3]
    assert "can batch into one `WHERE ... IN (...)` query" in row["whatToCheck"][0]
    assert "findAllById" not in row["whatToCheck"][0]
