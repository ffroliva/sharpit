"""Runtime Insights: ``large-persistence-context`` (BootUI ``OrmObservationsTests`` and SQLAlchemy ORM edge cases)."""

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
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

MS = 1_000_000
KIND = "large-persistence-context"
Row = dict[str, Any]


def _orm(
    entities: int | None,
    *,
    flush_nanos: int = MS,
    partial_flush_nanos: int = 0,
    entities_lower_bound: bool = False,
    incomplete: bool = False,
) -> Row:
    return {
        "source": "orm",
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else 3,
        "statementNanos": None if incomplete else 15 * MS,
        "connectionAcquisitions": None if incomplete else 1,
        "acquisitionNanos": None,
        "flushes": 1,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else flush_nanos,
        "partialFlushes": None if incomplete else 0,
        "partialFlushNanos": None if incomplete else partial_flush_nanos,
        "unknownFlushes": 0,
        "unknownFlushNanos": None if incomplete else 0,
        "dirtyEntities": 0,
        "entitiesInContext": entities,
        "entitiesLowerBound": entities_lower_bound,
        "flushTimeline": [],
    }


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(exposure, True))
        self.requests = 0

    def request(self, path: str, *sessions: Row) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        when = 1_000 + self.requests
        for session in sessions:
            self.journal.offer({**session, "requestId": request_id, "epochMillis": when})
        info = RequestInfo(
            request_id, "ctx", "POST", path, path, self.requests * 1_000 * MS, (self.requests * 1_000 + 100) * MS
        )
        self.journal.offer(http_event(info, [], when * MS, 200, path))
        return request_id

    def service(self) -> InsightsService:
        return InsightsService(self.journal)

    def report(self) -> Row:
        return self.service().report()

    def check(self, kind: str = KIND) -> Row:
        return next(c for c in self.report()["checks"] if c["kind"] == kind)

    def observations(self, kind: str = KIND) -> list[Row]:
        return [o for o in self.report()["observations"] if o["kind"] == kind]

    def detail(self, observation_id: str) -> Row:
        return self.service().insight(observation_id)


# ported: OrmObservationsTests.aContextOf500EntitiesInThreeRequestsIsReportedButASmallerOneIsNot
def test_a_context_of_500_entities_in_three_requests_is_reported_but_a_smaller_one_is_not() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/report/all", _orm(1_200))
        run.request("/api/report/page", _orm(499))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/report/all"
    assert obs["status"] == "OBSERVED"
    assert obs["listed"] is True
    assert obs["sentence"] == "`POST /api/report/all` held up to 1200 entities in its ORM session in 3 of 3 requests."
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == ["Request", "Entities at a flush", "Flush time (ms)"]
    assert detail["rows"][0]["cells"][1:3] == ["1200", "1.0"]


# ported: OrmObservationsTests.aLargeContextInFewerThanThreeRequestsOfARouteIsInsufficient
def test_a_large_context_in_fewer_than_three_requests_of_a_route_is_insufficient() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/report/twice", _orm(800, flush_nanos=6 * MS))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/report/twice"
    assert obs["status"] == "INSUFFICIENT"
    assert obs["listed"] is True
    assert obs["sentence"] == (
        "`POST /api/report/twice` held up to 800 entities in its ORM session in 2 of 2 requests. "
        "3 requests with 500 entities or more are needed to call it a pattern."
    )


# ported: OrmObservationsTests.subMillisecondSingleAutoFlushAndInsufficientLowCostPersistenceContextAreUnlistedByDefault
def test_insufficient_low_cost_persistence_context_is_unlisted_by_default() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/report/brief", _orm(600, flush_nanos=MS))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/report/brief"
    assert obs["status"] == "INSUFFICIENT"
    assert obs["listed"] is False
    assert obs["unlistedReason"] is not None


def test_lower_bound_entity_counts_say_at_least_and_never_up_to() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/report/bound", _orm(1_200, entities_lower_bound=True))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert "held at least 1200 entities" in obs["sentence"]
    assert "up to" not in obs["sentence"]
    assert any("lower bound" in text for text in obs["limitations"])
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][1] for row in detail["rows"]] == ["at least 1200"] * 3


def test_at_least_n_entities_holds_for_each_request_that_the_sentence_counts() -> None:
    run = Run()
    for entities in (1_200, 500, 510):
        run.request("/api/report/mixed", _orm(entities, entities_lower_bound=True))

    (row,) = run.observations()
    assert row["sentence"] == (
        "`POST /api/report/mixed` held at least 500 entities in its ORM session in 3 of 3 requests; the largest held "
        "at least 1200."
    )


def test_incomplete_flush_time_stays_unknown_while_entity_count_is_still_judged() -> None:
    run = Run()
    for _ in range(2):
        run.request("/api/report/inc", _orm(800, entities_lower_bound=True, incomplete=True))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["status"] == "INSUFFICIENT"
    assert obs["listed"] is False
    assert any("incomplete ORM flush timings" in text for text in obs["limitations"])
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][2] for row in detail["rows"]] == ["unknown", "unknown"]


def test_sessions_without_measured_entities_are_not_counted_in_eligible() -> None:
    run = Run()
    run.request("/api/read-only", _orm(None))
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["eligibleRequests"] == 0
    assert "1 request had an ORM session of unknown size" in str(check["reason"])


def test_a_request_with_one_session_of_unknown_size_is_uncounted_unless_another_was_large() -> None:
    run = Run()
    run.request("/api/small", _orm(10))
    for _ in range(2):
        run.request("/api/small", _orm(10), _orm(None))
    for _ in range(3):
        run.request("/api/large", _orm(None), _orm(1_200))

    check = run.check()

    assert check["eligibleRequests"] == 4
    assert "2 requests had an ORM session of unknown size" in str(check["reason"])
    assert [row["sentence"] for row in run.observations()] == [
        "`POST /api/large` held up to 1200 entities in its ORM session in 3 of 3 requests."
    ]


def test_large_persistence_context_advice_uses_sqlalchemy_2_apis() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/report/all", _orm(1_200))

    rows = run.observations()
    assert len(rows) == 1
    joined = " ".join(rows[0]["whatToCheck"])
    assert "columns" in joined
    assert "yield_per" in joined
    assert "expunge_all" in joined
    assert "session.execute(insert(Model), rows)" in joined
    assert "drops changes that are not flushed" in joined


def test_without_orm_sessions_or_with_core_only_large_context_is_not_applicable() -> None:
    run = Run()
    run.request("/api/core")
    run.journal.offer({"source": "sql", "requestId": "r1", "sql": "select 1", "provenance": "EXECUTION"})
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "No ORM session" in str(check["reason"])


def test_large_context_is_not_applicable_when_ids_are_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    for _ in range(3):
        run.request("/api/report/all", _orm(1_200))
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])


def test_real_sqlalchemy_session_with_500_entities_triggers_and_smaller_does_not() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class RowModel(Base):
        __tablename__ = "lpc_row"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    @app.post("/bulk")
    def bulk() -> dict[str, int]:
        with orm.Session(engine) as session:
            items = [RowModel(name=f"x{i}") for i in range(500)]
            session.add_all(items)
            session.commit()
            return {"count": len(items)}

    @app.get("/read")
    def read() -> dict[str, int]:
        with orm.Session(engine) as session:
            return {"count": len(session.scalars(sa.select(RowModel)).all())}

    @app.post("/small")
    def small() -> dict[str, int]:
        with orm.Session(engine) as session:
            items = [RowModel(name=f"s{i}") for i in range(10)]
            session.add_all(items)
            session.commit()
            return {"count": len(items)}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            for _ in range(3):
                assert client.post("/bulk").status_code == 200
                assert client.post("/small").status_code == 200
                assert client.get("/read").status_code == 200
            report = insights_service(handle.context).report()
        rows = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(rows) == 1
        assert rows[0]["subject"] == "POST /bulk"
        assert rows[0]["status"] == "OBSERVED"
        assert "at least 500" in rows[0]["sentence"]
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert "3 requests had an ORM session of unknown size" in str(check["reason"])
    finally:
        handle.uninstall_capture()
