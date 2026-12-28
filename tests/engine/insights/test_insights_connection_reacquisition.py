"""Runtime Insights: ``connection-reacquisition`` (BootUI ``ConnectionReacquisitionTests`` and SQLAlchemy cases)."""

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
from sharpit.engine.collectors.insights.kinds import connection_reacquisition as kind
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

MS = 1_000_000
KIND = "connection-reacquisition"
ROUTE = "GET /orders"
Row = dict[str, Any]


def _orm(
    acquisitions: int | None,
    acquisition_nanos: int | None,
    statements: int | None,
    *,
    max_pool_acquisitions: int | None = None,
    incomplete: bool = False,
    thread: str = "http-1",
) -> Row:
    event: Row = {
        "source": "orm",
        "thread": thread,
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else statements,
        "statementNanos": None if incomplete else (0 if statements is None else statements * MS),
        "connectionAcquisitions": None if incomplete else acquisitions,
        "acquisitionNanos": None if incomplete else acquisition_nanos,
        "flushes": 0,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else 0,
        "partialFlushes": None if incomplete else 0,
        "partialFlushNanos": None if incomplete else 0,
        "unknownFlushes": 0,
        "unknownFlushNanos": None if incomplete else 0,
        "dirtyEntities": 0,
        "entitiesInContext": None,
        "entitiesLowerBound": False,
        "flushTimeline": [],
    }
    most = acquisitions if max_pool_acquisitions is None else max_pool_acquisitions
    event["maxPoolAcquisitions"] = None if incomplete else most
    return event


def _sql(
    text: str,
    call_site: str | None,
    completed_nanos: int,
    *,
    thread: str = "http-1",
    execution_id: str | None = None,
) -> Row:
    event: Row = {
        "source": "sql",
        "sql": text,
        "callSite": call_site,
        "dataSource": "db",
        "failed": False,
        "provenance": "EXECUTION",
        "durationNanos": MS,
        "completedNanos": completed_nanos,
        "thread": thread,
    }
    if execution_id is not None:
        event["executionId"] = execution_id
    return event


def _tx(
    method: str,
    start_nanos: int,
    end_nanos: int,
    *,
    thread: str = "http-1",
    nested: bool = False,
    savepoint: bool = False,
) -> Row:
    return {
        "source": "transaction",
        "method": method,
        "startNanos": start_nanos,
        "durationNanos": end_nanos - max(0, start_nanos),
        "thread": thread,
        "nested": nested,
        "savepoint": savepoint,
        "rolledBack": False,
        "begun": True,
        "boundaryKnown": True,
    }


def _ai_call() -> Row:
    return {
        "source": "ai",
        "operation": "chat",
        "provider": "openai",
        "model": "gpt-4o",
        "inputTokens": 800,
        "outputTokens": 40,
        "finishReason": "stop",
        "failed": False,
        "durationNanos": 300 * MS,
        "thread": "http-1",
    }


def _rest_call() -> Row:
    return {
        "source": "rest-client",
        "method": "POST",
        "scheme": "http",
        "host": "billing:8080",
        "path": "/charge",
        "status": 200,
        "clientType": "httpx.Client",
        "failed": False,
        "durationNanos": 250 * MS,
        "thread": "http-1",
    }


class Run:
    def __init__(
        self,
        exposure: Exposure = Exposure.MASKED,
        panel_enabled: Any = None,
        without: str | None = None,
    ) -> None:
        sources = tuple(source for source in JOURNAL_SOURCES if source != without)
        self.journal = RuntimeJournal(sources=sources, masker=Masker(exposure, True))
        self.panel_enabled = panel_enabled
        self.requests = 0

    def request(self, orm_event: Row | None, *children: Row, route: str = ROUTE) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        when = 1_000 + self.requests
        for child in children:
            self.journal.offer({**child, "requestId": request_id, "epochMillis": when})
        if orm_event is not None:
            self.journal.offer({**orm_event, "requestId": request_id, "epochMillis": when})
        method, _, path = route.partition(" ")
        info = RequestInfo(
            request_id, "ctx", method, path, path, self.requests * 1_000 * MS, (self.requests * 1_000 + 30) * MS
        )
        self.journal.offer(http_event(info, [], when * MS, 200, path))
        return request_id

    def service(self) -> InsightsService:
        return InsightsService(self.journal, panel_enabled=self.panel_enabled)

    def report(self) -> Row:
        return self.service().report()

    def check(self) -> Row:
        return next(c for c in self.report()["checks"] if c["kind"] == KIND)

    def observations(self) -> list[Row]:
        return [o for o in self.report()["observations"] if o["kind"] == KIND]

    def detail(self, observation_id: str) -> Row:
        return self.service().insight(observation_id)


# ported: ConnectionReacquisitionTests.aSessionThatBorrowedTwoToFiveConnectionsInEachOfFourRequestsIsReportedWithItsEvidence  # noqa: E501
def test_a_session_that_borrowed_two_to_five_connections_in_each_of_four_requests_is_reported() -> None:
    run = Run()
    for acquisitions in range(2, 6):
        run.request(_orm(acquisitions, 3 * MS, acquisitions + 1))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == ROUTE
    assert obs["status"] == "OBSERVED"
    assert obs["sentence"] == (
        "`GET /orders` borrowed a DBAPI connection up to 5 times in one ORM session, in 4 of 4 requests."
    )
    assert obs["eligible"] == 4
    assert obs["affected"] == 4
    assert len(obs["exemplarRequestIds"]) == 3
    assert obs["exemplarRequestIds"][0] == "r4"
    assert len(obs["whatToCheck"]) == 2
    assert any("not the pool's total borrow count" in lim for lim in obs["limitations"])
    assert obs["listed"] is True
    assert obs["unlistedReason"] is None
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == ["Request", "Acquisitions", "Acquisition time (ms)", "Session SQL"]
    assert [row["cells"] for row in detail["rows"]] == [
        ["r4", "5", "3.0", "6"],
        ["r3", "4", "3.0", "5"],
        ["r2", "3", "3.0", "4"],
        ["r1", "2", "3.0", "3"],
    ]


# ported: ConnectionReacquisitionTests.aSessionThatBorrowedOneConnectionIsNeverReported
def test_a_session_that_borrowed_one_connection_is_never_reported() -> None:
    run = Run()
    for _ in range(5):
        run.request(_orm(1, MS, 8))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ConnectionReacquisitionTests.onlyTwoQualifyingRequestsAreInsufficient
def test_only_two_qualifying_requests_are_insufficient() -> None:
    run = Run()
    run.request(_orm(3, MS, 4))
    run.request(_orm(2, MS, 3))
    run.request(_orm(1, MS, 2))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "INSUFFICIENT"
    assert obs["affected"] == 2
    assert obs["listed"] is False
    assert obs["sentence"] == (
        "`GET /orders` borrowed a DBAPI connection up to 3 times in one ORM session, in 2 of 3 requests. "
        "3 requests with 2 acquisitions or more are needed to call it a pattern."
    )


# ported: ConnectionReacquisitionTests.requestsWithoutAHibernateSessionAreNotCountedAsEligible
def test_requests_without_an_orm_session_are_not_counted_as_eligible() -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(2, MS, 3))
    run.request(None)
    run.request(None)

    rows = run.observations()
    assert len(rows) == 1
    assert rows[0]["status"] == "OBSERVED"
    assert str(rows[0]["sentence"]).endswith("in 3 of 3 requests.")


# ported: ConnectionReacquisitionTests.aRouteWhoseRequestsHaveNoHibernateSessionIsNotReported
def test_a_route_whose_requests_have_no_orm_session_is_not_reported() -> None:
    run = Run()
    for _ in range(4):
        run.request(None, route="GET /plain")
    run.request(_orm(1, MS, 2), route="GET /other")

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: ConnectionReacquisitionTests.theStatementsAfterTheFirstTransactionEndedAreNamedWhenTheyCanBePlaced
def test_the_statements_after_the_first_transaction_ended_are_named_when_they_can_be_placed() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(3, 2 * MS, 4),
            _sql("select * from orders", "orders.py:12", 150),
            _tx("orders.list", 100, 200),
            _sql("select * from lines where order_id = ?", "views.py:40", 250),
            _sql("select * from lines where order_id = ?", "views.py:40", 300),
            _sql("select * from customer where id = ?", "customer.py:51", 350),
        )

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == [
        "Request",
        "Acquisitions",
        "Acquisition time (ms)",
        "Session SQL",
        "Call sites after the first transaction",
    ]
    assert [row["cells"][4] for row in detail["rows"]] == ["views.py:40, customer.py:51"] * 3
    assert any("after its first transaction ended" in lim for lim in obs["limitations"])
    assert not any("Call sites are omitted" in lim for lim in obs["limitations"])


# ported: ConnectionReacquisitionTests.aTransactionEndingTheRequestLeavesNoCallSitesButKeepsTheFinding
def test_a_transaction_ending_the_request_leaves_no_call_sites_but_keeps_the_finding() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _sql("select 1", "a.py:1", 120),
            _sql("select 2", "b.py:2", 150),
            _tx("orders.list", 100, 200),
        )

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "OBSERVED"
    assert len(run.detail(str(obs["id"]))["columns"]) == 4
    assert not any("Call sites" in lim for lim in obs["limitations"])


# ported: ConnectionReacquisitionTests.withoutRecordedTransactionsTheCallSitesAreOmittedAndTheLimitationSaysSo
def test_without_recorded_transactions_the_call_sites_are_omitted_and_the_limitation_says_so() -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(3, MS, 3), _sql("select 1", "a.py:1", 120), _sql("select 2", "b.py:2", 450))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "OBSERVED"
    assert "Call sites after the first transaction" not in run.detail(str(obs["id"]))["columns"]
    assert any("Call sites are omitted" in lim and "none was recorded" in lim for lim in obs["limitations"])


# ported: ConnectionReacquisitionTests.aTransactionWithoutAMonotonicTimeLeavesNoCallSitesAndIsCountedAsUnplaced
def test_a_transaction_without_a_monotonic_time_leaves_no_call_sites_and_is_counted_as_unplaced() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _sql("select 1", "a.py:1", 120),
            _tx("orders.list", -1, 200),
            _sql("select 2", "b.py:2", 450),
        )

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert len(run.detail(str(obs["id"]))["columns"]) == 4
    assert any("Call sites are omitted for 3 requests" in lim for lim in obs["limitations"])


def test_a_write_on_a_thread_without_a_recorded_transaction_leaves_no_call_sites() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _tx("orders.list", 100, 200),
            _sql("select 1", "same.py:1", 300),
            _sql("update orders set total = ?", "other.py:2", 320, thread="worker-9"),
        )

    (row,) = run.observations()
    assert len(run.detail(str(row["id"]))["columns"]) == 4
    assert any("Call sites are omitted for 3 requests" in lim for lim in row["limitations"])


# ported: ConnectionReacquisitionTests.aSequentialWorkerHandoffAfterTheFirstTransactionIsNamedToo
def test_a_sequential_worker_handoff_after_the_first_transaction_is_named_too() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _tx("orders.list", 100, 200),
            _sql("select 1", "same.py:1", 300),
            _sql("select 2", "other.py:2", 320, thread="worker-9"),
        )

    rows = run.observations()
    assert len(rows) == 1
    detail = run.detail(str(rows[0]["id"]))
    assert detail["rows"][0]["cells"][4] == "same.py:1, other.py:2"


# ported: ConnectionReacquisitionTests.anExecutedStatementWithoutAMonotonicTimeLeavesTheRequestUnplacedAndSaysSo
def test_an_executed_statement_without_a_monotonic_time_leaves_the_request_unplaced_and_says_so() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _tx("orders.list", 100, 200),
            _sql("select 1", "timed.py:1", 300),
            _sql("select 2", "untimed.py:2", -1),
        )

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "OBSERVED"
    assert len(run.detail(str(obs["id"]))["columns"]) == 4
    assert any("Call sites are omitted for 3 requests" in lim for lim in obs["limitations"])


# ported: ConnectionReacquisitionTests.anUnplacedRequestIsNotShownAsOneWhoseStatementsAllRanInsideTheTransaction
def test_an_unplaced_request_is_not_shown_as_one_whose_statements_all_ran_inside_the_transaction() -> None:
    run = Run()
    run.request(_orm(2, MS, 2), _tx("orders.list", 100, 200), _sql("select 1", "late.py:1", 300))
    run.request(_orm(2, MS, 2), _sql("select 1", "early.py:1", 120))
    run.request(_orm(2, MS, 2), _tx("orders.list", 100, 200), _sql("select 1", "in.py:1", 150))

    rows = run.observations()
    assert len(rows) == 1
    detail = run.detail(str(rows[0]["id"]))
    assert {row["cells"][4] for row in detail["rows"]} == {"late.py:1", "not placed", "-"}


# ported: ConnectionReacquisitionTests.theFirstTransactionIsTheOuterOneOfTheSessionsThread
def test_the_first_transaction_is_the_outer_one_of_the_sessions_thread() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _tx("audit.log", 100, 150, nested=True),
            _tx("orders.list", 100, 400),
            _sql("select 1", "inside.py:1", 300),
            _sql("select 2", "after.py:2", 500),
            _tx("other.tx", 50, 60, thread="worker-9"),
        )

    rows = run.observations()
    assert len(rows) == 1
    detail = run.detail(str(rows[0]["id"]))
    assert [row["cells"][4] for row in detail["rows"]] == ["after.py:2"] * 3


# ported: ConnectionReacquisitionTests.aDisabledTransactionsPanelKeepsTheCountAndOmitsTheCallSites
def test_a_disabled_transactions_panel_keeps_the_count_and_omits_the_call_sites() -> None:
    run = Run(panel_enabled=lambda panel: panel != "transactions")
    for _ in range(3):
        run.request(_orm(2, MS, 2), _tx("orders.list", 100, 200), _sql("select 1", "late.py:1", 300))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "OBSERVED"
    assert any("Call sites are omitted" in lim for lim in obs["limitations"])
    assert "Call sites after the first transaction" not in run.detail(str(obs["id"]))["columns"]


# ported: ConnectionReacquisitionTests.aPropagatedTasksStatementsAreNotCallSitesOfTheRequest
def test_a_propagated_tasks_statements_are_not_call_sites_of_the_request() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            _orm(2, MS, 2),
            _tx("orders.list", 100, 200),
            _sql("select 1", "late.py:1", 300),
            _sql("select 2", "task.py:2", 320, execution_id="async-1"),
        )

    rows = run.observations()
    assert len(rows) == 1
    detail = run.detail(str(rows[0]["id"]))
    assert [row["cells"][4] for row in detail["rows"]] == ["late.py:1"] * 3


# ported: ConnectionReacquisitionTests.quarkusAndWebFluxReportItWithoutPointingAtSqlAfterTheHandler
def test_fastapi_reports_minor_two_borrow_unlisted_without_pointing_at_sql_after_handler() -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(2, MS, 2))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "OBSERVED"
    assert obs["listed"] is False
    assert not any("lazy-sql-after" in lim for lim in obs["limitations"])


# ported: ConnectionReacquisitionTests.twoCheapBorrowsAcrossAnAiOrRestCallAreIgnoredAndLargerExternalCallRoutesNeverAdviseOneTransaction  # noqa: E501
def test_two_cheap_borrows_across_external_call_are_ignored_and_larger_never_advise_one_tx() -> None:
    run = Run()
    for _ in range(4):
        run.request(_orm(2, MS // 5, 2), _ai_call())
    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []

    for _ in range(4):
        run.request(_orm(4, 6 * MS, 4), _rest_call())
    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["listed"] is True
    assert not any("Run the reads in one transaction" in check for check in obs["whatToCheck"])
    assert "do not wrap external calls in a single transaction" in obs["whatToCheck"][0]


@pytest.mark.parametrize(("acquisition_ms", "reported"), [(4, 0), (5, 1)])
def test_two_borrows_around_an_outbound_http_call_are_ignored_under_5_ms(acquisition_ms: int, reported: int) -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(2, acquisition_ms * MS, 2), _rest_call())
    assert run.check()["status"] == "EVALUATED"
    assert len(run.observations()) == reported


ONE_TRANSACTION, VERIFY_FIRST = "Run the reads in one transaction", "only after verifying no outbound HTTP or AI call"


@pytest.mark.parametrize(
    ("run", "dropped", "advice"),
    [
        (Run(), None, ONE_TRANSACTION),
        (Run(without="ai"), None, ONE_TRANSACTION),
        (Run(without="rest-client"), None, VERIFY_FIRST),
        (Run(), "rest-client", VERIFY_FIRST),
        (Run(), "ai", VERIFY_FIRST),
        (Run(panel_enabled=lambda panel: panel != "ai"), None, VERIFY_FIRST),
    ],
    ids=["all recorded", "no ai source", "no rest-client source", "a lost HTTP call", "a lost AI call", "AI panel off"],
)
def test_one_transaction_is_advised_only_when_every_outbound_call_was_recorded(
    run: Run, dropped: str | None, advice: str
) -> None:
    for _ in range(3):
        run.request(_orm(3, None, 4))
    if dropped is not None:
        run.journal.count_dropped(dropped)
    (row,) = run.observations()
    assert advice in row["whatToCheck"][0]


@pytest.mark.parametrize("outbound_call", [_ai_call(), _rest_call()], ids=["ai", "rest-client"])
def test_two_borrows_of_unknown_time_around_an_outbound_call_are_not_taken_for_cheap_ones(outbound_call: Row) -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(2, None, 2), outbound_call, route="POST /chat")
    for _ in range(3):
        run.request(_orm(3, None, 4), route="POST /multi")

    rows = {row["subject"]: row for row in run.observations()}
    assert sorted(rows) == ["POST /chat", "POST /multi"]
    assert rows["POST /chat"]["listed"] is False
    assert "do not wrap external calls in a single transaction" in rows["POST /chat"]["whatToCheck"][0]
    obs = rows["POST /multi"]
    assert obs["listed"] is True
    assert any("not measured" in lim for lim in obs["limitations"])
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][2] for row in detail["rows"]] == ["unknown"] * 3


def _hero_app(
    expire_on_commit: bool, refresh_before: bool, refresh_after: bool
) -> tuple[Any, list[int], list[dict[str, Any]]]:
    """Three POSTs of a real session on SQLite: the finding, each session's acquisitions, and the answers."""
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Hero(Base):
        __tablename__ = "cr_hero"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)
        rank = sa.Column(sa.Integer, server_default=sa.text("7"))

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    make_session = orm.sessionmaker(engine, expire_on_commit=expire_on_commit)

    @app.post("/heroes")
    def create_hero() -> dict[str, Any]:
        with make_session() as session:
            hero = Hero(name="ada")
            session.add(hero)
            if refresh_before:
                session.flush()
                session.refresh(hero)
            session.commit()
            if refresh_after:
                session.refresh(hero)
            return {"id": hero.id, "name": hero.name, "rank": hero.rank}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            answers = [client.post("/heroes").json() for _ in range(3)]
            report = insights_service(handle.context).report()
            journal = handle.context.capture.journal
            assert journal is not None
            acquisitions = [event["maxPoolAcquisitions"] for event in journal.records("orm")]
    finally:
        handle.uninstall_capture()
    found = [o for o in report["observations"] if o["kind"] == KIND]
    return (found[0] if found else None), acquisitions, answers


def test_the_advice_ends_the_second_acquisition_of_a_real_session_and_neither_half_does_alone() -> None:
    before, acquisitions, answers = _hero_app(expire_on_commit=True, refresh_before=False, refresh_after=True)
    assert acquisitions == [2, 2, 2]
    assert before["subject"] == "POST /heroes"
    assert before["listed"] is False
    advice = before["whatToCheck"][1]
    assert "do both" in advice
    assert "with no refresh after it" in advice
    assert "`expire_on_commit=False`" in advice
    assert "stale" in advice

    # one half of the advice: the commit expires the object, so the response reads it again; or the refresh does
    assert _hero_app(expire_on_commit=True, refresh_before=True, refresh_after=False)[1] == [2, 2, 2]
    assert _hero_app(expire_on_commit=False, refresh_before=False, refresh_after=True)[1] == [2, 2, 2]

    finding, acquisitions, followed = _hero_app(expire_on_commit=False, refresh_before=True, refresh_after=False)
    assert acquisitions == [1, 1, 1]
    assert finding is None
    assert followed == answers  # the value the database set included


def _team_app(load_before: bool) -> tuple[Any, list[int]]:
    """Three POSTs that follow the advice for the object and answer with a relationship of it, loaded where asked."""
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Team(Base):
        __tablename__ = "cr_team"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    class Member(Base):
        __tablename__ = "cr_member"
        id = sa.Column(sa.Integer, primary_key=True)
        team_id = sa.Column(sa.ForeignKey("cr_team.id"))
        team = orm.relationship(Team)

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with orm.Session(engine) as seed:
        seed.add(Team(id=1, name="red"))
        seed.commit()

    @app.post("/members")
    def create_member() -> dict[str, Any]:
        with orm.Session(engine, expire_on_commit=False) as session:
            member = Member(team_id=1)
            session.add(member)
            session.flush()
            session.refresh(member, ["id", "team"] if load_before else None)
            session.commit()
            return {"id": member.id, "team": member.team.name}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            assert [client.post("/members").json()["team"] for _ in range(3)] == ["red"] * 3
            report = insights_service(handle.context).report()
            journal = handle.context.capture.journal
            assert journal is not None
            acquisitions = [event["maxPoolAcquisitions"] for event in journal.records("orm")]
    finally:
        handle.uninstall_capture()
    return next((o for o in report["observations"] if o["kind"] == KIND), None), acquisitions


def test_the_advice_says_to_load_a_relationship_before_the_commit_since_reading_it_after_borrows_again() -> None:
    finding, acquisitions = _team_app(load_before=False)
    assert acquisitions == [2, 2, 2]
    advice = finding["whatToCheck"][1]
    assert "load each relationship that the response reads before the commit" in advice
    assert '`session.refresh(obj, ["name"])`' in advice

    assert _team_app(load_before=True) == (None, [1, 1, 1])


@pytest.mark.parametrize("source", ["ai", "rest-client"])
def test_a_lost_outbound_call_makes_the_finding_partial_without_naming_a_missing_source(source: str) -> None:
    run = Run()
    for _ in range(3):
        run.request(_orm(3, None, 4))
    assert run.observations()[0]["status"] == "OBSERVED"

    run.journal.count_dropped(source)

    (row,) = run.observations()
    assert row["status"] == "PARTIAL"
    assert run.check()["status"] == "PARTIAL"
    assert not any("Without the" in text for text in row["limitations"])


def test_a_session_event_without_its_acquisitions_is_uncounted_and_not_zero() -> None:
    run = Run()
    run.request({key: value for key, value in _orm(3, MS, 3).items() if key != "maxPoolAcquisitions"})

    check = run.check()
    assert check["eligibleRequests"] == 0
    assert "1 request had incomplete ORM session records and is not counted." in str(check["reason"])


def test_two_engines_in_one_session_binds_are_not_a_reacquisition() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Left(Base):
        __tablename__ = "cr_left"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    class Right(Base):
        __tablename__ = "cr_right"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    sqla.detach_all()
    app = FastAPI()
    left_engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    right_engine = sa.create_engine(
        "sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False}
    )
    Left.__table__.create(left_engine)
    Right.__table__.create(right_engine)

    @app.post("/both")
    def write_both() -> dict[str, str]:
        with orm.Session(binds={Left: left_engine, Right: right_engine}) as session:
            session.add(Left(name="l"))
            session.add(Right(name="r"))
            session.commit()
        return {"ok": "yes"}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            for _ in range(3):
                assert client.post("/both").status_code == 200
            report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 3
        assert [o for o in report["observations"] if o["kind"] == KIND] == []
    finally:
        handle.uninstall_capture()


def test_incomplete_orm_acquisitions_are_uncounted_not_zero() -> None:
    run = Run()
    run.request(_orm(None, None, None, incomplete=True))
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["eligibleRequests"] == 0
    assert "incomplete ORM" in str(check["reason"])


def test_without_orm_sessions_or_withheld_ids_connection_reacquisition_is_not_applicable() -> None:
    empty = Run()
    empty.request(None, _sql("select 1", "a.py:1", 100))
    assert empty.check()["status"] == "NOT_APPLICABLE"
    assert "No ORM session" in str(empty.check()["reason"])

    withheld = Run(Exposure.METADATA_ONLY)
    for _ in range(3):
        withheld.request(_orm(3, MS, 4))
    assert withheld.check()["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(withheld.check()["reason"])


def test_the_advice_of_a_report_is_masked_once_in_the_exposure_in_force() -> None:
    run = Run()
    for route in ("GET /a", "GET /b", "GET /c"):
        for _ in range(3):
            run.request(_orm(3, None, 3), route=route)
    service = InsightsService(run.journal)
    shown, masked = "MASKED", list[str]()

    def mask(text: str) -> str | None:
        masked.append(text)
        return f"{shown}:{text}"

    service._mask = mask  # pyright: ignore[reportPrivateUsage]
    rows = [row for row in service.report()["observations"] if row["kind"] == KIND]

    assert len(rows) == 3
    assert {row["whatToCheck"][1] for row in rows} == {f"MASKED:{kind.REFRESH_CHECK}"}
    assert masked.count(kind.REFRESH_CHECK) == 1

    shown = "FULL"  # the exposure can change between two reports
    rows = [row for row in service.report()["observations"] if row["kind"] == KIND]
    assert {row["whatToCheck"][1] for row in rows} == {f"FULL:{kind.REFRESH_CHECK}"}


def test_only_what_a_kind_module_spells_out_counts_as_constant() -> None:
    (spec,) = [spec for spec in KINDS if spec.kind == KIND]
    assert kind.REFRESH_CHECK in spec.constant_texts
    assert set(kind.BASE_LIMITATIONS) <= spec.constant_texts
    assert all(isinstance(text, str) for spec in KINDS for text in spec.constant_texts)
