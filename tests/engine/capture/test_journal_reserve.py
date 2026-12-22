"""The runtime journal's reserved share: failed and slow events outlive a flood of routine ones (``EvidenceRing``)."""

from __future__ import annotations

import dataclasses
import random
import time
from collections import deque
from collections.abc import Iterator
from typing import Any, cast

import pytest

from fastapi import Response
from sharpit.engine.capture.activity_feed import render_feed
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_journal.dto import EVICTION_NOTE
from sharpit.engine.capture.request_journal.profiles import RequestJournalProfiles
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.settings import load_settings

SQL = frozenset({"sql"})


def _event(n: int, flagged: bool = False, **fields: object) -> dict[str, object]:
    return {"source": "sql", "n": n, "failedOrSlow": flagged, **fields}


def _offer(journal: RuntimeJournal, *events: dict[str, object]) -> None:
    for event in events:
        assert journal.offer(event) is True


def _kept(journal: RuntimeJournal) -> list[object]:
    return [event["n"] for event in journal.records("sql")]


def _flooded(max_events: int = 10) -> RuntimeJournal:
    """One failed event of a request, then a flood of routine ones."""
    journal = RuntimeJournal(max_events=max_events)
    _offer(journal, _event(0, True, requestId="r0", epochMillis=1_000))
    _offer(journal, *(_event(n) for n in range(1, 51)))
    return journal


# ported: RuntimeJournalTests.failedAndSlowEventsKeepTheirReservedShareThroughARoutineFlood
def test_failed_and_slow_events_keep_their_reserved_share_through_a_routine_flood() -> None:
    journal = _flooded()
    status = journal.status()
    assert _kept(journal) == [0, *range(42, 51)]
    assert status["retainedEvents"] == 10
    assert status["reservedEvents"] == 1
    assert status["reservedCapacity"] == 1
    assert status["evictedEvents"] == 41


# no BootUI test; covers AiCallEvents.java:101 and EmailCaptureService.java:115, whose flag is ``failed``
@pytest.mark.parametrize("offer", ["offer", "offer_flat"])
def test_a_failed_call_or_mail_is_reserved_by_its_failed_field(offer: str) -> None:
    journal = RuntimeJournal(max_events=10)
    for n in range(31):
        assert getattr(journal, offer)({"source": "ai", "n": n, "failed": n == 0})
    assert [event["n"] for event in journal.records("ai")] == [0, *range(22, 31)]


# no BootUI test; covers EvidenceRing.evictOne
def test_flagged_events_beyond_the_reserve_compete_by_age() -> None:
    journal = RuntimeJournal(max_events=10)
    _offer(journal, _event(0, True), _event(1, True), *(_event(n) for n in range(2, 11)))
    assert _kept(journal) == list(range(1, 11)), "two flagged events over a reserve of one: the oldest event goes"
    _offer(journal, *(_event(n) for n in range(11, 31)))
    assert _kept(journal) == [1, *range(22, 31)]


# no BootUI test; covers EvidenceRing.counts
def test_the_reserved_count_never_exceeds_its_capacity() -> None:
    journal = RuntimeJournal(max_events=20)
    _offer(journal, *(_event(n, True) for n in range(50)))
    status = journal.status()
    assert _kept(journal) == list(range(30, 50)), "a journal of flagged events only is a plain ring"
    assert status["reservedEvents"] == 2


# no BootUI test; covers EvidenceRing.evictOne under the byte bound
def test_the_byte_bound_evicts_routine_events_before_reserved_ones() -> None:
    journal = RuntimeJournal(max_events=100, max_bytes=3 * 40)  # an event below is charged 40 bytes at most
    _offer(journal, _event(0, True), *(_event(n) for n in range(1, 9)))
    assert _kept(journal) == [0, 7, 8]
    assert journal.status()["bindingBound"] == "BYTES"
    assert journal.status()["retainedBytes"] <= 3 * 40


class _EvidenceRing:
    """BootUI's ring, its two deques and ``evictOne`` line by line: what the journal's own layout is compared with."""

    def __init__(self, max_events: int, max_bytes: int) -> None:
        self.max_events, self.max_bytes, self.capacity = max_events, max_bytes, max_events // 10
        self.routine: deque[tuple[int, int]] = deque()
        self.reserved: deque[tuple[int, int]] = deque()

    def add(self, sequence: int, size: int, flagged: bool) -> None:
        (self.reserved if flagged else self.routine).append((sequence, size))
        while len(self.entries()) > self.max_events or sum(s for _, s in self.entries()) > self.max_bytes:
            self._evict_one()

    def _evict_one(self) -> None:
        if len(self.reserved) > self.capacity:
            oldest_first = not self.routine or self.reserved[0][0] < self.routine[0][0]
            (self.reserved if oldest_first else self.routine).popleft()
        else:
            (self.routine or self.reserved).popleft()

    def entries(self) -> list[tuple[int, int]]:
        return sorted([*self.routine, *self.reserved])


@pytest.mark.parametrize("share", [0.03, 0.2, 0.7])
@pytest.mark.parametrize("seed", range(3))
def test_the_journal_keeps_what_bootuis_ring_keeps(seed: int, share: float) -> None:
    rng = random.Random(seed)
    for max_events, max_bytes in ((12, 10_000), (30, 10_000), (40, 1_200), (1, 10_000)):
        journal = RuntimeJournal(max_events=max_events, max_bytes=max_bytes)
        ring = _EvidenceRing(max_events, max_bytes)
        for n in range(200):
            if n == 100:  # a new recording, and from here on the producers' path for an event of known size
                journal.discard()
                ring = _EvidenceRing(max_events, max_bytes)
            event = _event(n, rng.random() < share, text="x" * rng.randrange(60))
            size = sum(len(key) + (len(value) if type(value) is str else 8) for key, value in event.items())
            flagged = event["failedOrSlow"] is True
            assert journal.offer(event) if n < 100 else journal.offer_flat(cast("Any", event), size, 0, flagged)
            ring.add(n, size, flagged)
            window, status = journal.feed_window(SQL, 1_000), journal.status()
            assert [fed.sequence for fed in window.events] == [sequence for sequence, _ in reversed(ring.entries())]
            assert status["retainedBytes"] == sum(size for _, size in ring.entries())
            assert status["reservedEvents"] == min(len(ring.reserved), ring.capacity)


# no BootUI test; covers EvidenceRing.newestFirst and RuntimeJournal.java:754-755 (row ids keep their sequence)
def test_the_feed_window_keeps_a_reserved_events_own_sequence() -> None:
    journal = _flooded()
    window = journal.feed_window(SQL, 100)
    assert [fed.sequence for fed in window.events] == [*range(50, 41, -1), 0]
    assert [fed.event["n"] for fed in window.events] == [*range(50, 41, -1), 0]
    assert (window.retained, window.examined) == (10, 10)
    bounded = journal.feed_window(SQL, 3)
    assert [fed.sequence for fed in bounded.events] == [50, 49, 48]
    assert (bounded.retained, bounded.examined) == (10, 3)


# no BootUI test; covers EvidenceRing.counts: the oldest event of either deque
def test_the_oldest_retained_time_is_the_reserved_events() -> None:
    journal = _flooded()
    oldest = journal.feed_window(SQL, 100).events[-1]
    assert oldest.sequence == 0
    assert journal.status()["oldestRetainedAt"] == oldest.stamp


def test_every_read_returns_a_reserved_event_first() -> None:
    journal = RuntimeJournal(max_events=10)
    _offer(journal, {"source": "http", "requestId": "r0", "route": "GET /broken", "failedOrSlow": True})
    _offer(journal, *(_event(n, requestId="r0") for n in range(1, 51)))
    _, held, _, _ = journal.view(["http", "sql"])
    _, profile, _, _, sequences = journal.request_profile_view("r0")
    assert [event["route"] for event in held["http"]] == ["GET /broken"]
    assert len(held["sql"]) == 9
    assert journal.request_routes({"r0"}) == {"r0": "GET /broken"}
    assert [event["route"] for event in profile["http"]] == ["GET /broken"]
    assert max(sequences["http"]) < min(sequences["sql"])


# no BootUI test; covers EvidenceRing.clear: both deques are dropped and both move the loss horizon
def test_a_clear_drops_the_reserve_and_moves_the_loss_horizon_past_it() -> None:
    journal = _flooded()
    assert journal.view([])[3] is None, "no event of a unit of work was lost yet"
    journal.discard()
    status = journal.status()
    assert _kept(journal) == []
    assert (status["retainedEvents"], status["retainedBytes"], status["reservedEvents"]) == (0, 0, 0)
    assert journal.view([])[3] == 1_000
    _offer(journal, *(_event(n) for n in range(51, 81)))
    assert _kept(journal) == list(range(71, 81)), "no slot stays taken by the reserve of the cleared recording"


# no BootUI test; covers RequestJournalProfiles.java:732-737: the oldest retained event no longer proves completeness
def test_a_reserved_request_whose_statements_were_evicted_is_reported_incomplete() -> None:
    journal = RuntimeJournal(max_events=10)
    _offer(journal, {"source": "http", "requestId": "r0", "epochMillis": 1_000, "failedOrSlow": True})
    _offer(journal, *(_event(n, requestId="r0", epochMillis=1_001) for n in range(1, 31)))
    profile = RequestJournalProfiles(journal).profile("r0")
    assert profile["available"] is True
    assert EVICTION_NOTE in profile["notes"]


TEMPLATE = "/api/items/{id}"
EPOCH = 1_700_000_000_000
SLOW_MS = 2_000


def _request(n: int, millis: int, reserve: bool = True) -> dict[str, object]:
    """Request ``n``, 100 ms after the one before it; a slow one failed as well."""
    slow = millis >= SLOW_MS
    return {
        "source": "http", "requestId": f"r{n}", "method": "GET", "path": "/api/items/1", "routeTemplate": TEMPLATE,
        "route": f"GET {TEMPLATE}", "status": 500 if slow else 200, "epochMillis": EPOCH + n * 100,
        "durationNanos": millis * 1_000_000, "failedOrSlow": slow and reserve,
    }  # fmt: skip


def _turned_over(reserve: bool = True) -> RuntimeJournal:
    """A journal of 100 events after 2,000 requests, 1 percent of them slow: it keeps ten slow ones and the last 90."""
    journal = RuntimeJournal(max_events=100)
    for n in range(2_000):
        _offer(journal, _request(n, SLOW_MS if n % 100 == 0 else 20 if n % 10 < 7 else 29, reserve))
    return journal


def _comparison(journal: RuntimeJournal, request_id: str) -> dict[str, Any]:
    compared = RequestJournalProfiles(journal).profile(request_id)["routeComparison"]
    assert compared is not None
    return compared


# no BootUI test: BootUI compares with the aggregates of the whole run
def test_the_reserve_does_not_move_the_percentiles_of_a_route() -> None:
    compared, plain = (_comparison(_turned_over(reserve), "r1999") for reserve in (True, False))
    assert compared["p95Micros"] == 29_000
    assert compared["p95Micros"] == plain["p95Micros"]
    assert compared["p50Micros"] == plain["p50Micros"]


def test_a_request_slower_than_the_recent_ones_is_above_their_p95() -> None:
    journal = _turned_over()
    _offer(journal, _request(2_000, 500))
    assert _comparison(journal, "r2000")["standing"] == "ABOVE_P95"


def test_a_slow_request_inside_the_unbroken_run_is_in_the_sample() -> None:
    journal = _turned_over()
    _offer(journal, *(_request(n, SLOW_MS) for n in range(2_000, 2_005)))
    compared = _comparison(journal, "r2004")
    assert compared["requests"] == 95, "five older slow requests are kept by the reserve only"
    assert compared["p95Micros"] == SLOW_MS * 1_000


def test_a_journal_of_flagged_events_only_is_one_unbroken_run() -> None:
    journal = RuntimeJournal(max_events=20)
    _offer(journal, *(_request(n, SLOW_MS) for n in range(50)))
    assert _comparison(journal, "r49")["requests"] == 20


def _slow_only_at_the_byte_bound() -> RuntimeJournal:
    """The last 20 of 50 slow requests, fewer than the reserve holds: an eviction finds no routine one to take."""
    sized = RuntimeJournal()
    _offer(sized, _request(10, SLOW_MS))
    journal = RuntimeJournal(max_events=1_000, max_bytes=20 * sized.status()["retainedBytes"])
    _offer(journal, *(_request(n, SLOW_MS) for n in range(10, 60)))
    return journal


def test_flagged_events_with_no_event_lost_between_them_are_one_unbroken_run() -> None:
    journal = _slow_only_at_the_byte_bound()
    assert _kpis(journal)["latencySampleCount"] == 20
    assert _comparison(journal, "r59")["requests"] == 20
    assert project(journal).reserved["http"] == 0


def test_the_reserves_requests_are_not_judged_by_the_insights() -> None:
    journal = _turned_over()
    _offer(journal, *(_event(n) for n in range(30)))  # events of no request: their loss does not move the horizon
    held = journal.view(["http"])[1]["http"]
    judged = [request.request_id for request in project(journal).requests]
    assert held[0]["requestId"] == "r1000", "the reserve still holds an old slow request"
    assert judged == [f"r{n}" for n in range(1_940, 2_000)]


def _kpis(journal: RuntimeJournal) -> dict[str, Any]:
    feed = render_feed(journal, load_settings({}, {}))
    assert feed is not None
    return feed.kpis


@pytest.mark.parametrize(
    ("kpi", "expected"),
    [("p95LatencyMs", 29), ("errorRatePercent", 0.0), ("requestsPerMinute", 606.74), ("latencySampleCount", 90)],
)
def test_the_reserve_does_not_move_the_request_kpis(kpi: str, expected: float) -> None:
    assert _kpis(_turned_over())[kpi] == expected


def test_the_slowest_request_of_the_kpis_can_be_a_reserved_one() -> None:
    kpis = _kpis(_turned_over())
    assert kpis["slowestEndpointMs"] == SLOW_MS
    assert kpis["slowestEndpointRoute"] == TEMPLATE


def test_the_reserve_does_not_move_the_statement_rate() -> None:
    journal = RuntimeJournal(max_events=100)
    for n in range(2_000):
        slow, started = n % 100 == 0, EPOCH + n * 100
        _offer(journal, _event(n, slow, sql="select 1", durationNanos=1_000_000, startedAt=started))
    assert _kpis(journal)["sqlPerMinute"] == 606.74


World = tuple[Any, Any, Any]
ROUTINE = 60_000  # ms: no unit of work below reaches it
NAP_SECONDS = 0.005  # past a threshold of 1 ms


@pytest.fixture
def world(request: pytest.FixtureRequest) -> Iterator[World]:
    """A client, an engine and the handle of an app whose journal takes one source: ten events, one of them reserved."""
    sa = pytest.importorskip("sqlalchemy")
    from fastapi.testclient import TestClient

    from fastapi import FastAPI
    from sharpit import install
    from sharpit.engine import sqla

    sqla.detach_all()
    app = FastAPI()

    @app.get("/answer/{status}")
    def answer(status: int, response: Response, nap: float = 0) -> None:  # pyright: ignore[reportUnusedFunction]
        time.sleep(nap)
        response.status_code = status

    engine = sa.create_engine("sqlite://")
    handle = install(
        app, enabled="ON", show_banner=False, config_scan=False, engines=[engine],
        runtime_journal_sources=(request.param,), runtime_journal_max_events=10,
        activity_request_slow_threshold_ms=ROUTINE, sql_trace_slow_query_threshold_millis=ROUTINE,
        transactions_slow_transaction_threshold_millis=ROUTINE,
    )  # fmt: skip
    yield TestClient(app), engine, handle
    handle.uninstall_capture()
    sqla.detach_all()


def _values(handle: Any, source: str, field: str) -> list[object]:
    return [event[field] for event in handle.context.capture.journal.records(source)]


# no BootUI test of the event's flag; covers RequestSlowThreshold.isFailedOrSlow
@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["http"], indirect=True)
def test_a_5xx_request_is_reserved_and_a_4xx_one_is_not(world: World) -> None:
    client, _, handle = world
    sent = [client.get(f"/answer/{status}").status_code for status in (503, 404, *[200] * 20)]
    assert sent == [503, 404, *[200] * 20]
    assert _values(handle, "http", "status") == [503, *[200] * 9]


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["http"], indirect=True)
def test_a_slow_request_is_reserved(world: World) -> None:
    client, _, handle = world
    routine = handle.context.settings
    handle.context.settings = dataclasses.replace(routine, activity_request_slow_threshold_ms=1)
    assert client.get("/answer/202", params={"nap": NAP_SECONDS}).status_code == 202
    handle.context.settings = routine
    assert [client.get("/answer/200").status_code for _ in range(20)] == [200] * 20
    assert _values(handle, "http", "status") == [202, *[200] * 9]


# no BootUI test of the event's flag; covers SqlTraceRecorder.isFailedOrSlow
@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["sql"], indirect=True)
def test_a_failed_statement_is_reserved(world: World) -> None:
    import sqlalchemy as sa

    _, engine, handle = world
    with engine.connect() as conn:
        with pytest.raises(sa.exc.OperationalError):
            conn.execute(sa.text("select * from missing_table"))
        for _ in range(20):
            conn.execute(sa.text("select 1"))
    assert _values(handle, "sql", "failed") == [True, *[False] * 9]


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["sql"], indirect=True)
def test_a_slow_statement_is_reserved(world: World) -> None:
    import sqlalchemy as sa

    _, engine, handle = world
    recorder = handle.context.capture.sql_trace
    with engine.connect() as conn:
        conn.connection.driver_connection.create_function("nap", 0, lambda: time.sleep(NAP_SECONDS))
        recorder.slow_query_threshold_millis = 1
        conn.execute(sa.text("select nap()"))
        recorder.slow_query_threshold_millis = ROUTINE
        for _ in range(20):
            conn.execute(sa.text("select 1"))
    assert _values(handle, "sql", "sql") == ["select nap()", *["select ?"] * 9]


# no BootUI test of the event's flag; covers SqlTraceRecorder.releaseConnection
@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["connection"], indirect=True)
def test_a_connection_held_too_long_is_reserved(world: World) -> None:
    _, engine, handle = world
    recorder = handle.context.capture.sql_trace
    recorder.slow_query_threshold_millis = 1
    with engine.connect():
        time.sleep(NAP_SECONDS)
    recorder.slow_query_threshold_millis = ROUTINE
    for _ in range(20):
        with engine.connect():
            pass
    assert _values(handle, "connection", "failedOrSlow") == [True, *[False] * 9]


# no BootUI test of the event's flag; covers TransactionRecorder.java:340
@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("world", ["transaction"], indirect=True)
def test_a_failed_transaction_is_reserved(world: World) -> None:
    _, _, handle = world
    recorder = handle.context.capture.transactions

    def run(status: str, error: BaseException | None = None) -> None:
        opened = recorder.begin(1, parent=None, method="m", thread="t", trace_id=None, connection_id="c1")
        recorder.end(opened, status, error)

    run("ROLLED_BACK", RuntimeError("planted"))
    for _ in range(20):
        run("COMMITTED")
    assert _values(handle, "transaction", "failedOrSlow") == [True, *[False] * 9]


def _requests_from_the_reserve_only() -> RuntimeJournal:
    """Ten slow requests that failed, then enough events of no request to evict every routine event before them."""
    journal = RuntimeJournal(max_events=100)
    _offer(journal, *(_request(n, SLOW_MS) for n in range(10)))
    _offer(journal, *(_event(n) for n in range(200)))
    return journal


@pytest.mark.parametrize("kpi", ["requestsPerMinute", "errorRatePercent"])
def test_a_rate_with_requests_from_the_reserve_only_is_not_measured(kpi: str) -> None:
    kpis = _kpis(_requests_from_the_reserve_only())
    assert kpis["slowestEndpointMs"] == SLOW_MS
    assert kpis[kpi] is None


def test_the_statement_rate_of_statements_from_the_reserve_only_is_not_measured() -> None:
    journal = RuntimeJournal(max_events=100)
    for n in range(10):
        _offer(journal, _event(n, True, sql="select 1", durationNanos=1_000_000, startedAt=EPOCH + n * 100))
    _offer(journal, *({**_event(n), "source": "exception"} for n in range(200)))
    assert _kpis(journal)["sqlPerMinute"] is None
