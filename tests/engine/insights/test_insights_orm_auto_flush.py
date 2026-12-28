"""Runtime Insights: ``orm-auto-flush`` (BootUI ``OrmObservationsTests`` and SQLAlchemy ORM edge cases)."""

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
KIND = "orm-auto-flush"
Row = dict[str, Any]


def _orm(
    flushes: int,
    partial_flushes: int,
    statements: int,
    partial_flush_nanos: int,
    flush_nanos: int,
    entities: int | None,
    *,
    statement_nanos: int | None = None,
    unknown_flushes: int = 0,
    unknown_flush_nanos: int = 0,
    incomplete: bool = False,
) -> Row:
    stmt_ns = statements * 5 * MS if statement_nanos is None else statement_nanos
    return {
        "source": "orm",
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else statements,
        "statementNanos": None if incomplete else stmt_ns,
        "connectionAcquisitions": None if incomplete else 1,
        "acquisitionNanos": None,
        "flushes": flushes,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else flush_nanos,
        "partialFlushes": None if incomplete else partial_flushes,
        "partialFlushNanos": None if incomplete else partial_flush_nanos,
        "unknownFlushes": unknown_flushes,
        "unknownFlushNanos": None if incomplete else unknown_flush_nanos,
        "dirtyEntities": 0,
        "entitiesInContext": entities,
        "entitiesLowerBound": False,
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


# ported: OrmObservationsTests.repeatedWritingAutoFlushesAreReportedButAFlushAtCommitIsNot
def test_repeated_writing_auto_flushes_are_reported_but_a_flush_at_commit_is_not() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/tags/auto-flush", _orm(1, 3, 6, 4 * MS, 2 * MS, 12))
        run.request("/api/tags/read-then-write", _orm(1, 0, 4, 0, 2 * MS, 3))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/tags/auto-flush"
    assert obs["status"] == "OBSERVED"
    assert obs["sentence"] == (
        "`POST /api/tags/auto-flush` made the ORM write pending changes before a query up to "
        "3 times in one request, in 3 of 3 requests."
    )
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == ["Request", "Auto-flushes that wrote", "Auto-flushing (ms)", "ORM time (ms)"]
    assert detail["rows"][0]["cells"][1:4] == ["3", "4.0", "36"]


# ported: OrmObservationsTests.theThresholdIsPerRequestSoOneFlaggedRequestOfARouteIsReported
def test_the_threshold_is_per_request_so_one_flagged_request_of_a_route_is_reported() -> None:
    run = Run()
    run.request("/api/tags/once", _orm(1, 3, 6, 4 * MS, 2 * MS, 12))
    run.request("/api/tags/slow-flush", _orm(1, 1, 1, 3 * MS, 2 * MS, 12))
    for _ in range(3):
        run.request("/api/tags/quick-flush", _orm(1, 1, 6, MS, 2 * MS, 12))

    rows = run.observations()
    assert {(r["subject"], r["status"], r["listed"]) for r in rows} == {
        ("POST /api/tags/once", "OBSERVED", True),
        ("POST /api/tags/slow-flush", "OBSERVED", True),
    }
    assert (
        "`POST /api/tags/once` made the ORM write pending changes before a query up to 3 times in one request, "
        "in 1 of 1 request." in [r["sentence"] for r in rows]
    )


# ported: OrmObservationsTests.subMillisecondSingleAutoFlushAndInsufficientLowCostPersistenceContextAreUnlistedByDefault
def test_sub_millisecond_single_auto_flush_is_unlisted_by_default() -> None:
    run = Run()
    run.request("/api/tags/tiny-flush", _orm(0, 1, 1, 300_000, 0, 10, statement_nanos=700_000))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/tags/tiny-flush"
    assert obs["status"] == "OBSERVED"
    assert obs["listed"] is False
    assert obs["unlistedReason"] is not None


def test_orm_auto_flush_advice_names_session_no_autoflush() -> None:
    run = Run()
    run.request("/api/tags/once", _orm(1, 3, 6, 4 * MS, 2 * MS, 12))

    rows = run.observations()
    assert len(rows) == 1
    joined = " ".join(rows[0]["whatToCheck"])
    assert "session.no_autoflush" in joined


def test_incomplete_orm_timings_and_unknown_origin_flushes_are_not_counted_as_zero() -> None:
    run = Run()
    run.request("/api/unknown-origin", _orm(0, 0, 4, 0, 0, 12, unknown_flushes=2, unknown_flush_nanos=4 * MS))
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["eligibleRequests"] == 0
    assert "unknown origin" in str(check["reason"])

    incomplete_run = Run()
    incomplete_run.request("/api/inc", _orm(0, 0, 0, 0, 0, 12, incomplete=True))
    inc_check = incomplete_run.check()
    assert inc_check["status"] == "INSUFFICIENT"
    assert inc_check["eligibleRequests"] == 0
    assert "incomplete ORM" in str(inc_check["reason"])


def test_without_orm_sessions_or_with_core_only_orm_auto_flush_is_not_applicable() -> None:
    run = Run()
    run.request("/api/core")
    run.journal.offer({"source": "sql", "requestId": "r1", "sql": "select 1", "provenance": "EXECUTION"})
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "No ORM session" in str(check["reason"])


def test_orm_auto_flush_is_not_applicable_when_ids_are_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.request("/api/tags/once", _orm(1, 3, 6, 4 * MS, 2 * MS, 12))
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])


def test_real_sqlalchemy_session_auto_flushes_trigger_and_commit_only_does_not() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Tag(Base):
        __tablename__ = "af_tag"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    @app.post("/tags/af")
    def tags_af() -> dict[str, int]:
        with orm.Session(engine) as session:
            count = 0
            for i in range(3):
                session.add(Tag(name=f"t{i}"))
                count = int(session.scalar(sa.select(sa.func.count()).select_from(Tag)) or 0)
            session.commit()
        return {"count": count}

    @app.post("/tags/ok")
    def tags_ok() -> dict[str, str]:
        with orm.Session(engine) as session:
            session.add(Tag(name="clean"))
            session.commit()
        return {"ok": "yes"}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            assert client.post("/tags/af").status_code == 200
            assert client.post("/tags/ok").status_code == 200
            report = insights_service(handle.context).report()
        rows = [o for o in report["observations"] if o["kind"] == KIND]
        assert len(rows) == 1
        assert rows[0]["subject"] == "POST /tags/af"
        assert rows[0]["status"] == "OBSERVED"
    finally:
        handle.uninstall_capture()


def test_a_key_that_the_session_event_does_not_carry_is_unknown_and_not_zero() -> None:
    run = Run()
    event = _orm(4, 3 * MS, 0, 0, 5 * MS, 12)
    run.request("/api/complete", event)
    run.request("/api/no-origin", {key: value for key, value in event.items() if key != "unknownFlushes"})
    run.request("/api/no-time", {key: value for key, value in event.items() if key != "flushNanos"})

    assert [row["subject"] for row in run.observations()] == ["POST /api/complete"]
    assert "2 requests had incomplete ORM statement or flush timings and are not counted." in str(run.check()["reason"])


def test_the_advice_prefers_one_query_without_autoflush_and_warns_about_the_setting_for_all() -> None:
    run = Run()
    run.request("/api/complete", _orm(4, 3 * MS, 0, 0, 5 * MS, 12))

    advice = run.observations()[0]["whatToCheck"][1]
    assert "wrap that query alone in `with session.no_autoflush:`" in advice
    assert "returns old rows" in advice
