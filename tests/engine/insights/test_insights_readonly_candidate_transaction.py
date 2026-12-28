"""Runtime Insights: ``readonly-candidate-transaction`` (BootUI ``ReadOnlyCandidateTransactionTests``)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.collectors.insights.sql_readability import classify_readonly
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

MS = 1_000_000
KIND = "readonly-candidate-transaction"
ROUTE = "GET /api/tags/summary"
Row = dict[str, Any]


def _tx(
    rolled_back: bool,
    statements: int | None = None,
    flushes: int | None = None,
    dirty: int | None = None,
    *,
    read_only: bool = False,
    nested: bool = False,
    savepoint: bool = False,
    start_nanos: int = 100,
    duration_nanos: int = 100,
    method: str = "TagService.summary",
    rollback_only: bool = False,
    failure_class: str | None = None,
) -> Row:
    event: Row = {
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
    }
    if statements is not None:
        event["ormStatements"] = statements
    if flushes is not None:
        event["ormFlushes"] = flushes
    if dirty is not None:
        event["ormDirtyEntities"] = dirty
    return event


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
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))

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
    assert run.check()["status"] == "EVALUATED"
    assert run.check()["reason"] is None
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == ["Request", "Route", "Entities in the session", "Flush time (ms)", "Transaction (ms)"]


# ported: ReadOnlyCandidateTransactionTests.fewerThanThreeExecutionsIsInsufficient
def test_fewer_than_three_executions_is_insufficient() -> None:
    run = Run()
    for _ in range(2):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "INSUFFICIENT"
    assert str(obs["sentence"]).endswith("Reported from 3 transactions.")


# ported: ReadOnlyCandidateTransactionTests.aWriteInAnyExecutionKeepsTheBoundaryOutWithoutCallingItUncounted
def test_a_write_in_any_execution_keeps_the_route_out_without_calling_it_uncounted() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    run.request("GET", _tx(False, 2, 1, 0), _select(120), _sql("insert into links values (?)", 150))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []
    assert run.check()["reason"] is None


# ported: ReadOnlyCandidateTransactionTests.anEntityTheTransactionChangedKeepsTheBoundaryOut
def test_an_entity_the_transaction_changed_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "POST",
            _tx(False, 3, 1, 1),
            _select(120),
            _sql("update tags set label = ?", 150),
            _select(160),
        )

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aWriteInAnExecutionWithoutHibernateStillKeepsTheBoundaryOut
def test_a_write_in_an_execution_without_orm_still_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    run.request("GET", _tx(False, 0, 0, 0), _sql("update tags set label = ?", 150), include_default_orm=False)

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aNestedRunOfTheMethodThatWroteKeepsTheBoundaryOut
def test_a_nested_run_of_the_route_that_wrote_keeps_the_route_out() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    run.request("GET", _tx(False, 1, 1, 0, nested=True), _sql("update tags set label = ?", 150))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.whatCannotBeJudgedIsCountedAndNeverReported
def test_what_cannot_be_judged_is_counted_and_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    run.request("GET", _tx(False, 1, 0, 0), _select(120))
    run.request("GET", _tx(False, 1, 1, 0), _sql("select 1", None))
    run.request("GET", _tx(False, 3, 1, 0), _select(120))
    run.request("GET", _tx(True, 1, 1, 0), _select(120))

    assert run.observations() == []
    assert "4 executions of read-write transactions could not be judged" in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.aNestedRunOfTheMethodThatCouldNotBeJudgedKeepsTheBoundaryOutAndIsCounted
def test_a_nested_run_of_the_route_that_could_not_be_judged_keeps_it_out_and_is_counted() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    run.request("GET", _tx(True, 1, 0, 0, nested=True), _select(120))

    assert run.observations() == []
    assert "1 execution of read-write transactions could not be judged" in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.anOuterTransactionThatHoldsAnotherOrARolledBackSavepointIsNotJudgedFromTheMixedWork  # noqa: E501
def test_an_outer_transaction_holding_another_or_rolled_back_savepoint_is_not_judged() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150), path="/api/outer")
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150), path="/api/savepoint")
    run.request(
        "GET",
        _tx(False, 1, 1, 0, nested=True, start_nanos=130, duration_nanos=50),
        _tx(False, 2, 2, 0, start_nanos=100, duration_nanos=100),
        _select(120),
        _select(140),
        path="/api/outer",
    )
    run.request(
        "GET",
        _tx(True, 0, 0, 0, nested=True, savepoint=True, start_nanos=130, duration_nanos=20),
        _tx(False, 2, 1, 0, start_nanos=100, duration_nanos=100),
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
        run.request("GET", _tx(False, 1, 0, 0), _select(120))

    assert run.observations() == []
    check = run.check()
    assert check["status"] == "EVALUATED"
    assert "3 executions of read-write transactions could not be judged" in str(check["reason"])
    assert "No eligible work" not in str(check["reason"])


# ported: ReadOnlyCandidateTransactionTests.aStatementShortenedByTheRecorderIsNotReadableSoItsTransactionIsNotJudged
def test_a_statement_shortened_by_the_recorder_is_not_readable_so_its_transaction_is_not_judged() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0), _select(120), _sql("select * from tags where id in (…", 150))

    assert run.observations() == []
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.aMethodWithoutAnameIsNeverReported
def test_a_request_without_a_route_is_never_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("", _tx(False, 2, 1, 0), _select(120), _select(150), path="")

    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.aMethodWithoutHibernateWorkAndAnUnrecordedTransactionAreNotGapsOfAnyMethod
def test_a_route_without_orm_work_is_not_a_gap() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 0, 0, 0), _select(120), path="/api/core", include_default_orm=False)
    run.request("GET", _tx(False, 1, 1, 0, read_only=True), _select(120), path="/api/other")

    assert run.observations() == []
    assert "could not be judged" not in str(run.check()["reason"])


# ported: ReadOnlyCandidateTransactionTests.aReadOnlyTransactionIsNotACandidate
def test_a_read_only_transaction_is_not_a_candidate() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False, 2, 1, 0, read_only=True), _select(120), _select(150))

    assert run.observations() == []


# ported: ReadOnlyCandidateTransactionTests.onlyAQueryOrSessionControlWithoutAWriteWordIsRead
def test_only_a_query_or_session_control_without_a_write_word_or_function_is_read() -> None:
    reads = [
        "select * from tags",
        "  SELECT t.* FROM tags t WHERE t.updated_at > ?",
        "/* page */ select * from tags",
        "-- audit\nselect 1",
        "(select 1) union (select 2)",
        "with recent as (select * from tags) select * from recent",
        "values (1)",
        "set session x = 1",
        "savepoint s1",
        "select 1;",
        "select count(*) from tags where id in (?)",
    ]
    for sql in reads:
        assert classify_readonly(sql) == "read", sql

    not_reads = [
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
        "select setval('tags_seq', 5)",
        "select next value for tags_seq",
        "select * from tags for share",
        "select * from tags lock in share mode",
        "begin pkg.record_view(); end;",
        "select 1; call record_view(?)",
        "set x = 1; truncate table tags",
        "select record_view(?)",
        "",
        "   ",
        None,
    ]
    for sql in not_reads:
        assert classify_readonly(sql) != "read", sql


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
            rows = session.execute(sa.text("SELECT lower(name) FROM ro_commit_tag")).all()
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
        withheld.request("GET", _tx(False, 2, 1, 0), _select(120), _select(150))
    assert withheld.check()["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(withheld.check()["reason"])


def test_incomplete_orm_session_cannot_be_judged() -> None:
    run = Run()
    for _ in range(3):
        run.request("GET", _tx(False), _select(120), orm_event=_orm(incomplete=True))

    assert run.observations() == []
    assert "3 executions of read-write transactions could not be judged" in str(run.check()["reason"])
