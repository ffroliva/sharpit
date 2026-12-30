"""Runtime Insights: ``readonly-candidate-transaction`` (BootUI ``ReadOnlyCandidateTransactionTests``)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.work import lines_executed

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.kinds import readonly_candidate_transaction as kind
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, statement_effect
from sharpit.settings_registry import JOURNAL_SOURCES

MS = 1_000_000
KIND = "readonly-candidate-transaction"
ROUTE = "GET /api/tags/summary"
Row = dict[str, Any]


def _tx(
    rolled_back: bool,
    *,
    orm_session: bool | None = True,
    read_only: bool = False,
    nested: bool = False,
    savepoint: bool = False,
    start_nanos: int = 100,
    duration_nanos: int = 100,
    method: str = "TagService.summary",
    rollback_only: bool = False,
    failure_class: str | None = None,
) -> Row:
    """The event the recorder offers for a transaction that ended (``transaction_journal.event_packet``)."""
    return {
        "source": "transaction",
        "method": method,
        "rolledBack": rolled_back,
        "nested": nested,
        "savepoint": savepoint,
        "startNanos": start_nanos,
        "durationNanos": duration_nanos,
        "readOnly": read_only,
        "rollbackOnly": rollback_only,
        "failureClass": failure_class,
        "begun": True,
        "boundaryKnown": True,
        "thread": "http-1",
        "ormSession": orm_session,
    }


def _sql(statement: str, completed_nanos: int | None = 120) -> Row:
    event: Row = {
        "source": "sql",
        "sql": statement,
        "callSite": "repo.py:1",
        "dataSource": "db",
        "failed": False,
        "provenance": "EXECUTION",
        "durationNanos": 1,
        "thread": "http-1",
        "sqlEffect": statement_effect(statement, Dialect.POSTGRESQL),
    }
    if completed_nanos is not None:
        event["completedNanos"] = completed_nanos
    return event


def _select(completed_nanos: int = 120) -> Row:
    return _sql("select * from tags", completed_nanos)


def _orm(
    statements: int = 2,
    flushes: int = 1,
    dirty: int = 0,
    entities: int | None = 5,
    *,
    wrote: bool | None = False,
    incomplete: bool = False,
    entities_lower_bound: bool = False,
) -> Row:
    return {
        "source": "orm",
        "thread": "http-1",
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else statements,
        "statementNanos": None if incomplete else 0,
        "connectionAcquisitions": None if incomplete else 1,
        "maxPoolAcquisitions": None if incomplete else 1,
        "acquisitionNanos": None,
        "flushes": flushes,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else 0,
        "partialFlushes": None if incomplete else 0,
        "partialFlushNanos": None if incomplete else 0,
        "unknownFlushes": 0,
        "unknownFlushNanos": None if incomplete else 0,
        "dirtyEntities": dirty,
        "entitiesInContext": entities,
        "entitiesLowerBound": entities_lower_bound,
        "wrote": None if incomplete else wrote,
        "flushTimeline": [],
    }


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(exposure, True))
        self.requests = 0

    def request(
        self,
        method: str,
        *children: Row,
        path: str = "/api/tags/summary",
        orm_event: Row | None = None,
        include_default_orm: bool = True,
    ) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        when = 1_000 + self.requests
        for child in children:
            self.journal.offer({**child, "requestId": request_id, "epochMillis": when})
        if orm_event is not None:
            self.journal.offer({**orm_event, "requestId": request_id, "epochMillis": when})
        elif include_default_orm:
            self.journal.offer({**_orm(), "requestId": request_id, "epochMillis": when})
        info = RequestInfo(
            request_id, "ctx", method, path, path, self.requests * 1_000 * MS, (self.requests * 1_000 + 100) * MS
        )
        event = http_event(info, [], when * MS, 200, path)
        if not method and not path:
            event["route"] = ""
        self.journal.offer(event)
        return request_id

    def service(self) -> InsightsService:
        return InsightsService(self.journal)

    def report(self) -> Row:
        return self.service().report()

    def check(self) -> Row:
        return next(c for c in self.report()["checks"] if c["kind"] == KIND)

    def observations(self) -> list[Row]:
        return [o for o in self.report()["observations"] if o["kind"] == KIND]

    def detail(self, observation_id: str) -> Row:
        return self.service().insight(observation_id)


# ported: ReadOnlyCandidateTransactionTests.aBoundaryWhoseEveryExecutionWasCleanIsReportedWithItsMethodAndExecutionsButNotListedByDefault  # noqa: E501
def test_a_route_whose_every_execution_was_clean_is_reported_with_its_executions() -> None:
    run = Run()
    for _ in range(4):
        run.request("GET", _tx(False), _select(120), _select(150))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == ROUTE
    assert obs["status"] == "OBSERVED"
    assert obs["sentence"] == f"`{ROUTE}` ran 4 read-write transactions that changed no entity and issued no write."
    assert obs["listed"] is True
    assert obs["unlistedReason"] is None
    assert any("commit()" in check for check in obs["whatToCheck"])
    assert any("execution_options(postgresql_readonly=True)" in check for check in obs["whatToCheck"])
    assert any("PostgreSQL" in check for check in obs["whatToCheck"])
    assert any("Keep the transaction read-write" in check for check in obs["whatToCheck"])
    assert any("retained window" in lim for lim in obs["limitations"])
    assert any("`count(integer)`" in lim and "SQLite" in lim and "`t.f`" in lim for lim in obs["limitations"])
    assert run.check()["status"] == "EVALUATED"
    assert run.check()["reason"] is None
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == ["Request", "Route", "Entities in the session", "Flush time (ms)", "Transaction (ms)"]


# ported: ReadOnlyCandidateTransactionTests.fewerThanThreeExecutionsIsInsufficient
def test_fewer_than_three_executions_is_insufficient() -> None:
    run = Run()
    for _ in range(2):
        run.request("GET", _tx(False), _select(120), _select(150))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "INSUFFICIENT"
    assert str(obs["sentence"]).endswith("Reported from 3 transactions.")


# ported: ReadOnlyCandidateTransactionTests.aWriteInAnyExecutionKeepsTheBoundaryOutWithoutCallingItUncounted
def test_a_write_in_any_execution_keeps_the_route_out_without_calling_it_uncounted() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request("GET", _tx(False), _select(120), _sql("insert into links values (?)", 150))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []
    assert run.check()["reason"] is None


@pytest.mark.parametrize("session", [{"wrote": True}, {"dirty": 1}], ids=["wrote", "changed-an-entity"])
def test_a_session_that_counted_a_write_keeps_the_route_out_whatever_its_statements_show(session: Row) -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), orm_event=_orm(1))
    run.request("GET", _tx(False), _select(120), orm_event=_orm(1, **session))

    assert run.observations() == []
    assert run.check()["reason"] is None


# ported: ReadOnlyCandidateTransactionTests.anEntityTheTransactionChangedKeepsTheBoundaryOut
def test_an_entity_the_transaction_changed_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            _tx(False),
            _select(120),
            _sql("update tags set label = ?", 150),
            _select(160),
            orm_event=_orm(statements=3, dirty=1, wrote=True),
        )

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aWriteInAnExecutionWithoutHibernateStillKeepsTheBoundaryOut
def test_a_write_in_an_execution_without_orm_still_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request("GET", _tx(False, orm_session=False), _sql("update tags set label = ?", 150), include_default_orm=False)

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aNestedRunOfTheMethodThatWroteKeepsTheBoundaryOut
def test_a_nested_run_of_the_route_that_wrote_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request(
        "GET", _tx(False, nested=True), _sql("update tags set label = ?", 150), orm_event=_orm(1, dirty=1, wrote=True)
    )

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.whatCannotBeJudgedIsCountedAndNeverReported
def test_what_cannot_be_judged_is_counted_and_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request("GET", _tx(False), _sql("select 1", None), orm_event=_orm(statements=1))
    run.request("GET", _tx(False), _select(120), orm_event=_orm(statements=3))
    run.request("GET", _tx(True, failure_class="sqlite3.OperationalError"), _select(120), orm_event=_orm(statements=1))

    assert run.observations() == []
    # BootUI's fourth, a session that never flushed, is a read here: SQLAlchemy flushes only what is pending
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.aNestedRunOfTheMethodThatCouldNotBeJudgedKeepsTheBoundaryOutAndIsCounted
def test_a_nested_run_of_the_route_that_could_not_be_judged_keeps_it_out_and_is_counted() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request("GET", _tx(True, nested=True, failure_class="sqlite3.OperationalError"), _select(120))

    assert run.observations() == []
    assert "1 execution of read-write transactions could not be judged" in str(run.check()["reason"])


def _closed(start_nanos: int = 300) -> Row:
    """A second session of the request that was closed without a commit, which SQLAlchemy rolls back."""
    return _tx(True, start_nanos=start_nanos)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("select nextval('s')", "1 execution of read-write transactions could not be judged"),
        ("select * from tags for update", "1 execution of read-write transactions could not be judged"),
        ("insert into links values (?)", None),
    ],
    ids=["sequence", "lock", "write"],
)
def test_a_closed_session_whose_statement_is_no_read_keeps_the_route_out(sql: str, reason: str | None) -> None:
    """A read-only connection breaks the route even though this transaction never commits."""
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    run.request("GET", _tx(False), _select(120), _closed(), _sql(sql, 320))

    assert run.observations() == []
    assert run.check()["reason"] == reason if reason is None else reason in str(run.check()["reason"])


def test_a_closed_session_that_only_read_neither_counts_nor_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _closed(), _select(320))

    assert [row["sentence"] for row in run.observations()] == [
        f"`{ROUTE}` ran 3 read-write transactions that changed no entity and issued no write."
    ]
    assert run.check()["reason"] is None


@pytest.mark.parametrize("with_another", [True, False], ids=["beside-a-committed-one", "alone"])
def test_a_transaction_still_open_after_its_request_keeps_the_route_out(with_another: bool) -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    committed = [_tx(False), _select(120)] if with_another else []
    request_id = run.request("GET", *committed, _sql("select nextval('s')", 320), orm_event=_orm(1))
    still_open = {**_tx(False, start_nanos=300), "durationNanos": None, "boundaryKnown": False, "requestId": request_id}
    service = InsightsService(run.journal, open_transactions=lambda: (still_open,))

    report = service.report()

    assert [o for o in report["observations"] if o["kind"] == KIND] == []
    check = next(c for c in report["checks"] if c["kind"] == KIND)
    assert "of read-write transactions could not be judged" in str(check["reason"])


@pytest.mark.parametrize("with_another", [True, False], ids=["beside-a-committed-one", "alone"])
@pytest.mark.parametrize("sql", ["select nextval('s')", "insert into links values (?)"], ids=["sequence", "write"])
def test_a_statement_outside_every_transaction_that_is_no_read_keeps_the_route_out(
    sql: str, with_another: bool
) -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150))
    committed = [_tx(False), _select(120)] if with_another else []
    run.request("GET", *committed, _sql(sql, 320), orm_event=_orm(1))

    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.anOuterTransactionThatHoldsAnotherOrARolledBackSavepointIsNotJudgedFromTheMixedWork  # noqa: E501
def test_an_outer_transaction_holding_another_or_rolled_back_savepoint_is_not_judged() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150), path="/api/outer")
        run.request("GET", _tx(False), _select(120), _select(150), path="/api/savepoint")
    run.request(
        "GET",
        _tx(False, nested=True, start_nanos=130, duration_nanos=50),
        _tx(False, start_nanos=100, duration_nanos=100),
        _select(120),
        _select(140),
        path="/api/outer",
    )
    run.request(
        "GET",
        _tx(True, nested=True, savepoint=True, start_nanos=130, duration_nanos=20),
        _tx(False, start_nanos=100, duration_nanos=100),
        _select(120),
        _select(150),
        path="/api/savepoint",
    )

    assert run.observations() == []
    # outer of /api/outer (mixed), outer of /api/savepoint (mixed), and the rolled-back savepoint on /api/savepoint
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.whenNothingCouldBeJudgedTheCheckSaysSoInsteadOfNoEligibleWork
def test_when_nothing_could_be_judged_the_check_says_so_instead_of_no_eligible_work() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), orm_event=_orm(statements=2))

    assert run.observations() == []
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert "3 executions of read-write transactions could not be judged" in str(check["reason"])
    assert "No eligible work" not in str(check["reason"])


# ported: ReadOnlyCandidateTransactionTests.aStatementShortenedByTheRecorderIsNotReadableSoItsTransactionIsNotJudged.
# The recorder's cut hides nothing here: it judged the whole statement, and one too long to scan stays unknown.
@pytest.mark.parametrize(("effect", "judged"), [("read", True), ("unknown", False)])
def test_a_shortened_text_is_judged_by_what_the_whole_statement_did(effect: str, judged: bool) -> None:
    run = Run()
    shortened = {**_sql("select * from tags where id in (…", 150), "sqlEffect": effect}
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), shortened)

    assert bool(run.observations()) is judged
    assert ("could not be judged" in str(run.check()["reason"])) is not judged


# ported: ReadOnlyCandidateTransactionTests.aMethodWithoutAnameIsNeverReported
def test_a_request_without_a_route_is_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("", _tx(False), _select(120), _select(150), path="")

    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aMethodWithoutHibernateWorkAndAnUnrecordedTransactionAreNotGapsOfAnyMethod
def test_a_route_without_orm_work_and_a_transaction_of_unknown_work_are_not_gaps_of_any_route() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, orm_session=False), _select(120), path="/api/core", include_default_orm=False)
        run.request("GET", _tx(False, orm_session=None), _select(120), path="/api/other", include_default_orm=False)
    run.request("GET", path="/api/orm-only")  # without one ORM session in the run, the check would not apply at all

    check = run.check()
    assert run.observations() == []
    assert check["status"] == "INSUFFICIENT"
    assert "could not be judged" not in str(check["reason"])


# ported: ReadOnlyCandidateTransactionTests.aReadOnlyTransactionIsNotACandidate
def test_a_read_only_transaction_is_not_a_candidate() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, read_only=True), _select(120), _select(150))

    assert run.observations() == []


@pytest.mark.parametrize(
    "sql",
    [
        "select my_side_effect_fn(?)",
        "select * from tags for update",
        "select nextval(?)",
    ],
    ids=["function-call", "for-update", "nextval"],
)
def test_function_call_for_update_and_nextval_cannot_be_judged_and_are_never_candidates(sql: str) -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _sql(sql, 120), orm_event=_orm(statements=1, flushes=0, wrote=None))

    assert run.observations() == []
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert "3 executions of read-write transactions could not be judged" in str(check["reason"])


def test_only_committed_transactions_count_a_closed_read_session_is_not_reported() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Tag(Base):
        __tablename__ = "ro_commit_tag"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with orm.Session(engine) as seed:
        seed.add(Tag(name="a"))
        seed.commit()

    @app.get("/closed")
    def read_closed() -> dict[str, int]:
        with orm.Session(engine) as session:
            rows = session.scalars(sa.select(Tag)).all()
        return {"n": len(rows)}

    @app.get("/committed")
    def read_committed() -> dict[str, int]:
        with orm.Session(engine) as session:
            rows = session.scalars(sa.select(Tag)).all()
            session.commit()
        return {"n": len(rows)}

    @app.get("/text-func")
    def read_text_func() -> dict[str, int]:
        with orm.Session(engine) as session:
            rows = session.execute(sa.text("SELECT hex(name) FROM ro_commit_tag")).all()
            session.commit()
        return {"n": len(rows)}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            for _ in range(3):
                assert client.get("/closed").status_code == 200
                assert client.get("/committed").status_code == 200
                assert client.get("/text-func").status_code == 200
            report = insights_service(handle.context).report()
        rows = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(rows) == 1
        assert rows[0]["subject"] == "GET /committed"
        assert rows[0]["status"] == "OBSERVED"
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert "3 executions of read-write transactions could not be judged" in str(check["reason"])
    finally:
        handle.uninstall_capture()


def test_without_orm_sessions_or_withheld_ids_readonly_candidate_is_not_applicable() -> None:
    empty = Run()
    empty.request("GET", _tx(False), _select(120), include_default_orm=False)
    assert empty.check()["status"] == "NOT_APPLICABLE"
    assert "No ORM session" in str(empty.check()["reason"])

    withheld = Run(Exposure.METADATA_ONLY)
    for _ in range(3):
        withheld.request("GET", _tx(False), _select(120), _select(150))
    assert withheld.check()["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(withheld.check()["reason"])


def test_incomplete_orm_session_cannot_be_judged() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), orm_event=_orm(incomplete=True))

    assert run.observations() == []
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


def test_every_execution_past_the_twenty_shown_rows_is_counted_as_truncated() -> None:
    run = Run()
    for _ in range(50):
        run.request("GET", _tx(False), _select(120), _select(150))

    detail = run.detail(str(run.observations()[0]["id"]))
    assert len(detail["rows"]) == 20
    assert detail["truncated"] == 30


def test_a_session_that_never_flushed_is_judged_since_sqlalchemy_flushes_only_what_is_pending() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), _select(150), orm_event=_orm(flushes=0))

    assert [row["status"] for row in run.observations()] == ["OBSERVED"]


@pytest.mark.parametrize("key", ["statements", "dirtyEntities"])
def test_a_count_that_the_session_event_does_not_carry_is_unknown_and_not_zero(key: str) -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), orm_event={k: v for k, v in _orm(1).items() if k != key})

    assert run.observations() == []
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


@pytest.mark.parametrize("answer", [{}, {"sqlEffect": None}, {"sqlEffect": "READ"}, {"sqlEffect": "unknown"}])
def test_a_statement_whose_event_does_not_say_that_it_is_a_read_is_not_one(answer: Row) -> None:
    run = Run()
    statement = {**{k: v for k, v in _select().items() if k != "sqlEffect"}, **answer}
    for _ in range(3):
        run.request("GET", _tx(False), statement, orm_event=_orm(1))

    assert run.observations() == []
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


@pytest.mark.parametrize("shape", ["one-after-the-other", "savepoints-in-one"])
def test_the_work_for_one_request_follows_its_events_and_not_its_transactions_times_its_statements(shape: str) -> None:
    many = 5_000
    transactions = [_tx(False, start_nanos=100 * i, duration_nanos=50) for i in range(1, many + 1)]
    if shape == "savepoints-in-one":
        transactions = [{**tx, "savepoint": True, "nested": True} for tx in transactions[1:]]
        transactions.append(_tx(False, start_nanos=0, duration_nanos=100 * many + 100))
    run = Run()
    run.request(
        "GET", *transactions, *(_select(100 * i + 20) for i in range(1, many + 1)), orm_event=_orm(statements=many)
    )
    snapshot = project(run.journal)
    limit = 250 * many  # 216 for each, at 500 as at 2,000 transactions; one pass more for each is 5,000
    found: list[Any] = []

    lines = lines_executed(lambda: found.append(kind.evaluate(snapshot)), limit)

    assert lines <= limit, f"more than {limit} lines for {many} transactions and as many statements"
    assert [finding.affected for finding in found[0].findings] == [1 if shape == "savepoints-in-one" else many]


def test_a_transaction_that_core_alone_committed_is_not_orm_work() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")
    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})

    @app.get("/core-commit")
    def core_commit() -> None:
        with orm.Session(engine) as session:
            session.execute(sa.select(1))
        with engine.begin() as connection:
            connection.execute(sa.select(2))

    @app.get("/orm-commit")
    def orm_commit() -> None:
        with orm.Session(engine) as session:
            session.execute(sa.select(1))
            session.commit()

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            for _ in range(3):
                assert client.get("/core-commit").status_code == 200
                assert client.get("/orm-commit").status_code == 200
            report = insights_service(handle.context).report()
    finally:
        handle.uninstall_capture()
    assert [row["subject"] for row in report["observations"] if row["kind"] == KIND] == ["GET /orm-commit"]


def test_stale_open_stub_for_a_committed_transaction_does_not_suppress_the_route() -> None:
    secret = "sk_" + "live_" + "a1B2" * 6
    thread = f"worker {secret}"
    run = Run()
    last_id = ""
    for _ in range(3):
        last_id = run.request(
            "GET",
            {**_tx(False, start_nanos=100), "thread": thread, "endThread": thread},
            {**_select(120), "thread": thread},
            {**_select(150), "thread": thread},
        )
    stale_open = {
        **_tx(False, start_nanos=100),
        "thread": thread,
        "durationNanos": -1,
        "boundaryKnown": False,
        "requestId": last_id,
    }
    service = InsightsService(run.journal, open_transactions=lambda: (stale_open,))
    report = service.report()
    assert [o["subject"] for o in report["observations"] if o["kind"] == KIND] == [ROUTE]
    assert secret not in str(report)
