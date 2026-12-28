"""Runtime Insights: ``slow-flush`` (BootUI ``SlowFlushTests`` and SQLAlchemy ORM edge cases)."""

from __future__ import annotations

import json
import secrets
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
KIND = "slow-flush"
Row = dict[str, Any]


def _flushing(
    flush_nanos: int,
    partial_nanos: int,
    statements: int,
    entities: int | None,
    *,
    partial_flushes: int | None = None,
    unknown_flushes: int = 0,
    unknown_flush_nanos: int = 0,
    entities_lower_bound: bool = False,
    incomplete: bool = False,
) -> Row:
    auto_count = (1 if partial_nanos > 0 else 0) if partial_flushes is None else partial_flushes
    return {
        "source": "orm",
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else statements,
        "statementNanos": None if incomplete else statements * 5 * MS,
        "connectionAcquisitions": None if incomplete else 1,
        "acquisitionNanos": None,
        "flushes": 1 if flush_nanos > 0 else 0,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else flush_nanos,
        "partialFlushes": None if incomplete else auto_count,
        "partialFlushNanos": None if incomplete else partial_nanos,
        "unknownFlushes": unknown_flushes,
        "unknownFlushNanos": None if incomplete else unknown_flush_nanos,
        "dirtyEntities": 0,
        "entitiesInContext": entities,
        "entitiesLowerBound": entities_lower_bound,
        "flushTimeline": [],
    }


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED, max_events: int = 10_000) -> None:
        self.journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=max_events, masker=Masker(exposure, True))
        self.requests = 0

    def request(self, path: str, *sessions: Row, epoch_ms: int | None = None, matched: bool = True) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        when = (1_000 + self.requests) if epoch_ms is None else epoch_ms
        for session in sessions:
            self.journal.offer({**session, "requestId": request_id, "epochMillis": when})
        template = path if matched else None
        info = RequestInfo(
            request_id, "ctx", "POST", path, template, self.requests * 1_000 * MS, (self.requests * 1_000 + 100) * MS
        )
        self.journal.offer(http_event(info, [], when * MS, 200, template))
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


# ported: SlowFlushTests.aRouteWithThreeRequestsOverTheBarsIsReportedWithItsFullAndAutoFlushTimes
def test_a_route_with_three_requests_over_the_bars_is_reported_with_its_full_and_auto_flush_times() -> None:
    run = Run()
    run.request("/api/export", _flushing(150 * MS, 0, 4, 1_200))
    run.request("/api/export", _flushing(200 * MS, 0, 4, 1_500))
    run.request("/api/export", _flushing(120 * MS, 0, 4, 900))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert obs["subject"] == "POST /api/export"
    assert obs["status"] == "OBSERVED"
    assert obs["sentence"] == (
        "`POST /api/export` spent up to 200 ms flushing its ORM session in one request, "
        "in 3 of 3 requests. Those 3 took at least 100 ms and a fifth of their ORM time each."
    )
    assert any("`large-persistence-context`" in check for check in obs["whatToCheck"])
    assert (
        "The flush timeline keeps only the first 16 flushes of a session; totals still include all."
        in obs["limitations"]
    )
    detail = run.detail(str(obs["id"]))
    assert detail["columns"] == [
        "Request",
        "Flush time (ms)",
        "Of which auto-flushes (ms)",
        "Most entities in a session",
    ]
    assert [row["cells"][1:4] for row in detail["rows"]] == [
        ["200", "0.0", "1500"],
        ["150", "0.0", "1200"],
        ["120", "0.0", "900"],
    ]


# ported: SlowFlushTests.autoFlushTimeCountsTowardTheBarAndIsShownApart
def test_auto_flush_time_counts_toward_the_bar_and_is_shown_apart() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/mixed", _flushing(40 * MS, 60 * MS, 4, 900))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert "spent up to 100 ms" in obs["sentence"]
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][1:3] for row in detail["rows"]] == [["100", "60"], ["100", "60"], ["100", "60"]]


# ported: SlowFlushTests.aFlushTimeJustUnder100MillisecondsIsNotReported
def test_a_flush_time_just_under_100_milliseconds_is_not_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/almost", _flushing(99 * MS, 0, 4, 900))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: SlowFlushTests.fastFlushesAreNotReported
def test_fast_flushes_are_not_reported() -> None:
    run = Run()
    for _ in range(5):
        run.request("/api/quick", _flushing(5 * MS, 0, 4, 20))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: SlowFlushTests.aSlowFlushInTwoRequestsOnlyIsNotReported
def test_a_slow_flush_in_two_requests_only_is_not_reported() -> None:
    run = Run()
    run.request("/api/twice", _flushing(150 * MS, 0, 4, 800))
    run.request("/api/twice", _flushing(150 * MS, 0, 4, 800))
    run.request("/api/twice", _flushing(5 * MS, 0, 4, 20))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: SlowFlushTests.aSlowFlushThatIsUnderAFifthOfTheRequestsOrmTimeIsNotReported
def test_a_slow_flush_that_is_under_a_fifth_of_the_requests_orm_time_is_not_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/statements", _flushing(100 * MS, 0, 100, 800))

    assert run.check()["status"] == "EVALUATED"
    assert run.observations() == []


# ported: SlowFlushTests.theShareIsPerRequestSoThreeSlowRequestsAmongManyAreStillCounted
def test_the_share_is_per_request_so_three_slow_requests_among_many_are_still_counted() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/mixed-load", _flushing(150 * MS, 0, 4, 800))
    run.request("/api/mixed-load", _flushing(5 * MS, 0, 4, 20))
    run.request("/api/mixed-load", _flushing(100 * MS, 0, 100, 800))

    rows = run.observations()
    assert len(rows) == 1
    assert "in 3 of 5 requests" in rows[0]["sentence"]


# ported: SlowFlushTests.aRequestWithTwoSessionsAddsTheirFlushTimes
def test_a_request_with_two_sessions_adds_their_flush_times() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/two-sessions", _flushing(60 * MS, 0, 4, 40), _flushing(60 * MS, 0, 4, 40))

    rows = run.observations()
    assert len(rows) == 1
    assert "spent up to 120 ms" in rows[0]["sentence"]


# ported: SlowFlushTests.aShareOfExactlyAFifthIsReported
def test_a_share_of_exactly_a_fifth_is_reported() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/fifth", _flushing(100 * MS, 0, 80, 40))

    assert len(run.observations()) == 1


# ported: SlowFlushTests.autoFlushChecksThatWroteNothingAreSlowFlushTimeButNotAnAutoFlushFinding
def test_auto_flush_checks_that_wrote_nothing_are_slow_flush_time_but_not_an_auto_flush_finding() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/checks-only", _flushing(0, 150 * MS, 4, 300, partial_flushes=0))

    assert len(run.observations(KIND)) == 1
    assert run.check("orm-auto-flush")["status"] == "EVALUATED"
    assert run.observations("orm-auto-flush") == []


# ported: SlowFlushTests.aContextSizeThatWasNeverMeasuredIsShownAsUnknown
@pytest.mark.parametrize("unmeasured", [None, -1], ids=["null", "minus-one"])
def test_a_context_size_that_was_never_measured_is_shown_as_unknown(unmeasured: int | None) -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/auto-only", _flushing(0, 150 * MS, 4, unmeasured))

    rows = run.observations()
    assert len(rows) == 1
    detail = run.detail(str(rows[0]["id"]))
    assert [row["cells"][3] for row in detail["rows"]] == ["unknown", "unknown", "unknown"]


def test_slow_flush_advice_uses_sqlalchemy_2_apis() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/export", _flushing(150 * MS, 0, 4, 1_200))

    rows = run.observations()
    assert len(rows) == 1
    joined = " ".join(rows[0]["whatToCheck"])
    assert "session.no_autoflush" in joined
    assert "session.execute(insert(Model), rows)" in joined
    assert "drops changes that are not flushed" in joined
    assert "yield_per" in joined
    assert "expunge_all" in joined
    assert "columns" in joined


def test_lower_bound_entity_count_is_shown_as_at_least_and_explained() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/export", _flushing(150 * MS, 0, 4, 1_200, entities_lower_bound=True))

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][3] for row in detail["rows"]] == ["at least 1200"] * 3
    assert any("lower bound" in text for text in obs["limitations"])


def test_incomplete_orm_timings_are_never_turned_into_zero_and_are_reported_uncounted() -> None:
    run = Run()
    for _ in range(3):
        run.request("/api/mixed", _flushing(150 * MS, 0, 4, 600))
    run.request("/api/mixed", _flushing(0, 0, 0, 600, incomplete=True))

    rows = run.observations()
    assert len(rows) == 1
    assert "in 3 of 3 requests" in rows[0]["sentence"]
    assert any("incomplete ORM" in text for text in rows[0]["limitations"])
    assert "incomplete ORM" in str(run.check()["reason"])

    only_incomplete = Run()
    only_incomplete.request("/api/unknown", _flushing(0, 0, 0, 600, incomplete=True))
    check = only_incomplete.check()
    assert check["status"] == "INSUFFICIENT"
    assert check["eligibleRequests"] == 0
    assert "incomplete ORM" in str(check["reason"])


def test_unknown_origin_flushes_count_toward_total_flush_time_with_unknown_auto_share() -> None:
    run = Run()
    for _ in range(3):
        run.request(
            "/api/wrapped",
            _flushing(20 * MS, 0, 4, 300, partial_flushes=0, unknown_flushes=1, unknown_flush_nanos=100 * MS),
        )

    rows = run.observations()
    assert len(rows) == 1
    obs = rows[0]
    assert "spent up to 120 ms" in obs["sentence"]
    detail = run.detail(str(obs["id"]))
    assert [row["cells"][1:3] for row in detail["rows"]] == [["120", "unknown"]] * 3
    assert any("unrecognized caller" in text for text in obs["limitations"])


def test_without_orm_sessions_or_with_sqlalchemy_core_only_slow_flush_is_not_applicable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Plain journal with HTTP + SQL (SQLAlchemy Core only, no ORM sessions)
    run = Run()
    run.request("/api/core")
    run.journal.offer({"source": "sql", "requestId": "r1", "sql": "select 1", "provenance": "EXECUTION"})
    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "No ORM session" in str(check["reason"])

    # Real FastAPI install using SQLAlchemy Core only (engine.connect, no Session)
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip("sqlalchemy.orm")
    sqla.detach_all()
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    try:
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
        checks = {c["kind"]: c for c in insights_service(handle.context).report()["checks"]}
        assert checks[KIND]["status"] == "NOT_APPLICABLE"
        assert "No ORM session" in str(checks[KIND]["reason"])
    finally:
        handle.uninstall_capture()

    # Without sqlalchemy.orm imported at all
    import sys

    sqla.detach_all()
    loaded = sys.modules["sqlalchemy.orm"]
    monkeypatch.delitem(sys.modules, "sqlalchemy.orm")
    core_handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    try:
        checks = {c["kind"]: c for c in insights_service(core_handle.context).report()["checks"]}
        assert checks[KIND]["status"] == "NOT_APPLICABLE"
        assert "sqlalchemy.orm is not imported" in str(checks[KIND]["reason"])
    finally:
        core_handle.uninstall_capture()
        monkeypatch.setitem(sys.modules, "sqlalchemy.orm", loaded)


def test_slow_flush_is_not_applicable_when_ids_are_withheld() -> None:
    run = Run(Exposure.METADATA_ONLY)
    for _ in range(3):
        run.request("/api/export", _flushing(150 * MS, 0, 4, 1_200))

    check = run.check()
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])


def test_dropped_orm_events_are_never_reported_as_not_applicable() -> None:
    run = Run()
    run.journal.count_dropped("orm")
    check = run.check()
    assert check["status"] == "INSUFFICIENT"
    assert "dropped 1 events" in str(check["reason"])


def test_slow_flush_read_has_no_side_effects(no_side_effects: Any) -> None:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(no_side_effects.state_dir))
    no_side_effects.installed()
    no_side_effects.unblock_network()
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)
    assert client.get("/sharpit/api/runtime-insights").status_code == 200
    assert no_side_effects.violations == []


def test_secret_in_route_is_masked_and_never_leaks() -> None:
    canary = secrets.token_hex(16)
    run = Run()
    for _ in range(3):
        run.request(f"/api/export/{canary}", _flushing(150 * MS, 0, 4, 1_200), matched=False)
    rows = run.observations()
    assert len(rows) == 1
    dumped = json.dumps([run.report(), run.detail(str(rows[0]["id"]))])
    assert canary not in dumped


def test_real_sqlalchemy_orm_session_produces_evaluated_check_without_false_positive() -> None:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")

    class Base(orm.DeclarativeBase):
        pass

    class Item(Base):
        __tablename__ = "sf_item"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    sqla.detach_all()
    app = FastAPI()
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    @app.post("/items")
    def create_item() -> dict[str, str]:
        with orm.Session(engine) as session:
            session.add(Item(name="a"))
            session.commit()
        return {"ok": "yes"}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            assert client.post("/items").status_code == 200
            report = insights_service(handle.context).report()
        check = next(c for c in report["checks"] if c["kind"] == KIND)
        assert check["status"] == "EVALUATED"
        assert check["eligibleRequests"] == 1
    finally:
        handle.uninstall_capture()
