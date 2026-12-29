"""Capture and verify real server responses for Runtime Insights findings and Live Activity request timelines.

Each scenario drives real ``InsightsService`` and ``RequestJournalProfiles`` (and real FastAPI + SQLAlchemy ORM +
``httpx.MockTransport`` capture for live outbound/ORM/source-off checks) and pins the exact JSON responses under
``tests/fixtures/insights/insights_ui_responses.json``. If any endpoint or DTO shape changes, this test fails so
UI tests cannot drift from the server.
"""

from __future__ import annotations

import gc
import itertools
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture import outbound
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.journal_events import (
    CALL_ENDED_AT,
    DEPENDENCY_EXIT_AT,
    ON_EVENT_LOOP,
    RESPONSE_ENDED_AT,
)
from sharpit.engine.capture.request_journal import RequestJournalProfiles
from sharpit.engine.capture.transaction_journal import event_packet as build_tx_event
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors import gc_pauses
from sharpit.fastapi.adapter import SharpitHandle
from sharpit.settings_registry import JOURNAL_SOURCES

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")

pytestmark = pytest.mark.needs_sqlalchemy

FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "insights" / "insights_ui_responses.json"
LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
MS = 1_000_000
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_OPEN: list[tuple[SharpitHandle, Any]] = []


class _Base(orm.DeclarativeBase):
    pass


class _Item(_Base):
    __tablename__ = "items"

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(100), nullable=False)


@pytest.fixture(autouse=True)
def _cleanup() -> Iterator[None]:
    yield
    while _OPEN:
        handle, engine = _OPEN.pop()
        handle.uninstall_capture()
        engine.dispose()
    sqla.detach_all()


def _tx(
    request_id: str,
    method: str,
    *,
    start: int,
    end: int,
    orm_session: bool = False,
    rolled_back: bool = False,
) -> dict[str, Any]:
    event, _, _ = build_tx_event(
        epoch_millis=1_700_000_000_000,
        duration_nanos=end - start,
        trace_id=None,
        request_id=request_id,
        thread="worker-1",
        end_thread="worker-1",
        failed_or_slow=False,
        method=method,
        rolled_back=rolled_back,
        nested=False,
        savepoint=False,
        start_nanos=start,
        fail_cls=None,
        begun=True,
        boundary_known=True,
        orm_session=orm_session,
    )
    return dict(event)


def _sql(
    request_id: str,
    sql: str,
    *,
    completed: int,
    duration: int = 5 * MS,
    call_site: str | None = "app/orders.py:42",
    sql_effect: str = "read",
    on_event_loop: bool = False,
    data_source: str = "default",
) -> dict[str, Any]:
    return {
        "source": "sql",
        "epochMillis": 1_700_000_000_000,
        "startedAt": 1_700_000_000_000,
        "requestId": request_id,
        "traceId": None,
        "thread": "asyncio-loop" if on_event_loop else "worker-1",
        "sql": sql,
        "dataSource": data_source,
        "durationNanos": duration,
        "completedNanos": completed,
        "failed": False,
        "provenance": "EXECUTION",
        "batchSize": 1,
        "callSite": call_site,
        "sqlEffect": sql_effect,
        ON_EVENT_LOOP: on_event_loop,
    }


def _rest(
    request_id: str,
    method: str,
    host: str,
    path: str,
    *,
    completed: int,
    duration: int = 40 * MS,
    status: int = 200,
    client_type: str = "httpx.Client",
    on_event_loop: bool = False,
    failed: bool = False,
) -> dict[str, Any]:
    return {
        "source": outbound.SOURCE,
        "epochMillis": 1_700_000_000_000,
        "requestId": request_id,
        "traceId": None,
        "thread": "asyncio-loop" if on_event_loop else "worker-1",
        "durationNanos": duration,
        "completedNanos": completed,
        "method": method,
        "scheme": "https",
        "host": host,
        "path": path,
        "status": status,
        "clientType": client_type,
        "failed": failed,
        "cancelled": False,
        "failedOrSlow": failed or status >= 400 or duration >= 1_000 * MS,
        "errorType": None,
        "codePathStamp": 0,
        ON_EVENT_LOOP: on_event_loop,
    }


def _orm(
    request_id: str,
    *,
    statements: int | None = 2,
    statement_nanos: int | None = 10 * MS,
    acquisitions: int | None = 1,
    max_pool_acquisitions: int | None = 1,
    flushes: int = 1,
    flush_nanos: int | None = 10 * MS,
    auto_flushes: int | None = 0,
    auto_flush_nanos: int | None = 0,
    unknown_flushes: int = 0,
    unknown_flush_nanos: int | None = 0,
    entities: int | None = 10,
    entities_lower_bound: bool = True,
    incomplete: bool = False,
    wrote: bool = False,
    flush_timeline: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "source": "orm",
        "epochMillis": 1_700_000_000_000,
        "durationNanos": 20 * MS,
        "requestId": request_id,
        "traceId": None,
        "thread": "worker-1",
        "persistenceUnit": None,
        "statementsIncomplete": incomplete,
        "statements": None if incomplete else statements,
        "statementNanos": None if incomplete else statement_nanos,
        "connectionAcquisitions": None if incomplete else acquisitions,
        "maxPoolAcquisitions": None if incomplete else max_pool_acquisitions,
        "acquisitionNanos": None,
        "flushes": flushes,
        "commitFlushes": 0,
        "flushNanos": None if incomplete else flush_nanos,
        "partialFlushes": None if incomplete else auto_flushes,
        "partialFlushNanos": None if incomplete else auto_flush_nanos,
        "unknownFlushes": unknown_flushes,
        "unknownFlushNanos": None if incomplete else unknown_flush_nanos,
        "dirtyEntities": 0,
        "entitiesInContext": entities,
        "entitiesLowerBound": entities_lower_bound,
        "wrote": wrote,
        "flushTimeline": flush_timeline or [],
    }


def _http_req(
    journal: RuntimeJournal,
    rid: str,
    method: str,
    route: str,
    *,
    start_ns: int,
    duration_ns: int,
    epoch_ms: int,
    extra: dict[str, Any] | None = None,
) -> None:
    info = RequestInfo(rid, "ctx", method, route, route, start_ns, start_ns + duration_ns)
    event = http_event(info, [], epoch_ms * MS, 200, route)
    if extra:
        event = {**event, **extra}
    journal.offer(event)


def _epoch(offset: int) -> int:
    return 1_700_000_000_000 + offset * 1_000


def _seed_orm_kinds(journal: RuntimeJournal, next_rid: Callable[[], str]) -> None:
    """Seed events for slow-flush, orm-auto-flush, large-persistence-context, connection-reacquisition and readonly."""
    # 1. slow-flush (listed OBSERVED): 3 requests with 140 ms flush time >= 20% ORM time
    for i in range(3):
        rid = next_rid()
        base = (i + 1) * 1_000 * MS
        journal.offer(_orm(rid, statements=2, statement_nanos=20 * MS, flushes=1, flush_nanos=140 * MS, entities=120))
        _http_req(journal, rid, "POST", "/api/slow-flush", start_ns=base, duration_ns=200 * MS, epoch_ms=_epoch(i))

    # 2. orm-auto-flush: prominent (listed: 4 auto-flushes) + low-cost (unlisted: 1 auto-flush, 1 ms)
    for i in range(3):
        rid = next_rid()
        base = (10 + i) * 1_000 * MS
        journal.offer(
            _orm(
                rid,
                statements=5,
                statement_nanos=10 * MS,
                flushes=0,
                flush_nanos=0,
                auto_flushes=4,
                auto_flush_nanos=15 * MS,
                entities=40,
                wrote=True,
            )
        )
        _http_req(journal, rid, "POST", "/api/auto-flush", start_ns=base, duration_ns=40 * MS, epoch_ms=_epoch(10 + i))
    rid = next_rid()
    journal.offer(
        _orm(
            rid,
            statements=1,
            statement_nanos=1 * MS,
            flushes=0,
            flush_nanos=0,
            auto_flushes=1,
            auto_flush_nanos=1 * MS,
            entities=5,
            wrote=True,
        )
    )
    _http_req(
        journal, rid, "POST", "/api/auto-flush-cheap", start_ns=15_000 * MS, duration_ns=10 * MS, epoch_ms=_epoch(15)
    )

    # 3. large-persistence-context: listed (550 entities x 3) + unlisted insufficient (520 entities x 1, 1 ms flush)
    for i in range(3):
        rid = next_rid()
        base = (20 + i) * 1_000 * MS
        journal.offer(
            _orm(rid, statements=3, statement_nanos=10 * MS, flushes=1, flush_nanos=20 * MS, entities=550 + i * 10)
        )
        _http_req(journal, rid, "GET", "/api/large-ctx", start_ns=base, duration_ns=60 * MS, epoch_ms=_epoch(20 + i))
    rid = next_rid()
    journal.offer(_orm(rid, statements=1, statement_nanos=1 * MS, flushes=1, flush_nanos=1 * MS, entities=520))
    _http_req(
        journal, rid, "GET", "/api/large-ctx-small", start_ns=25_000 * MS, duration_ns=15 * MS, epoch_ms=_epoch(25)
    )

    # 4. connection-reacquisition: prominent (3 acquisitions + call site column) + unlisted (2 acquisitions)
    for i in range(3):
        rid = next_rid()
        base = (30 + i) * 1_000 * MS
        journal.offer(_tx(rid, "app/orders.py:20", start=base + 1 * MS, end=base + 10 * MS, orm_session=True))
        journal.offer(
            _sql(rid, "SELECT id FROM orders WHERE id = ?", completed=base + 5 * MS, call_site="app/orders.py:22")
        )
        journal.offer(
            _sql(rid, "SELECT id FROM items WHERE order_id = ?", completed=base + 20 * MS, call_site="app/orders.py:35")
        )
        journal.offer(_orm(rid, acquisitions=3, max_pool_acquisitions=3, flushes=0, flush_nanos=0, entities=8))
        _http_req(journal, rid, "POST", "/api/reacquire", start_ns=base, duration_ns=40 * MS, epoch_ms=_epoch(30 + i))
    for i in range(3):
        rid = next_rid()
        base = (35 + i) * 1_000 * MS
        journal.offer(_orm(rid, acquisitions=2, max_pool_acquisitions=2, flushes=0, flush_nanos=0, entities=4))
        _http_req(
            journal, rid, "POST", "/api/commit-refresh", start_ns=base, duration_ns=20 * MS, epoch_ms=_epoch(35 + i)
        )

    # 5. readonly-candidate-transaction (listed OBSERVED): 3 committed read-only ORM transactions
    for i in range(3):
        rid = next_rid()
        base = (40 + i) * 1_000 * MS
        journal.offer(_tx(rid, "app/catalog.py:15", start=base + 1 * MS, end=base + 15 * MS, orm_session=True))
        journal.offer(
            _sql(
                rid,
                "SELECT id, name FROM items",
                completed=base + 8 * MS,
                call_site="app/catalog.py:16",
                sql_effect="read",
            )
        )
        journal.offer(
            _orm(rid, statements=1, statement_nanos=5 * MS, flushes=0, flush_nanos=0, entities=12, wrote=False)
        )
        _http_req(journal, rid, "GET", "/api/readonly-tx", start_ns=base, duration_ns=20 * MS, epoch_ms=_epoch(40 + i))


def _seed_runtime_kinds(journal: RuntimeJournal, next_rid: Callable[[], str]) -> None:
    """Seed events for work-after-response, event-loop-blocking, transaction-across-remote-call and gc-inflated."""
    # 6. work-after-response: listed (yield dependency + 80 ms SQL) + unlisted (10 ms single read SQL)
    rid = next_rid()
    base = 50_000 * MS
    journal.offer(
        _sql(
            rid,
            "INSERT INTO audit (id) VALUES (?)",
            completed=base + 95 * MS,
            duration=80 * MS,
            call_site="app/deps.py:29",
            sql_effect="write",
        )
    )
    _http_req(
        journal,
        rid,
        "POST",
        "/api/after-response",
        start_ns=base,
        duration_ns=15 * MS,
        epoch_ms=_epoch(50),
        extra={RESPONSE_ENDED_AT: base + 15 * MS, DEPENDENCY_EXIT_AT: base + 15 * MS, CALL_ENDED_AT: base + 100 * MS},
    )
    rid = next_rid()
    base = 51_000 * MS
    journal.offer(
        _sql(
            rid,
            "SELECT id FROM items WHERE id = ?",
            completed=base + 25 * MS,
            duration=10 * MS,
            call_site="app/bg.py:14",
            sql_effect="read",
        )
    )
    _http_req(
        journal,
        rid,
        "GET",
        "/api/after-response-minor",
        start_ns=base,
        duration_ns=15 * MS,
        epoch_ms=_epoch(51),
        extra={RESPONSE_ENDED_AT: base + 15 * MS, CALL_ENDED_AT: base + 30 * MS},
    )

    # 7. event-loop-blocking: SQL on loop (21 requests -> exercises truncated=1!) + sync HTTP call on loop
    for i in range(21):
        rid = next_rid()
        base = (60 + i) * 1_000 * MS
        journal.offer(
            _sql(
                rid,
                "SELECT id FROM orders WHERE id = ?",
                completed=base + 12 * MS,
                duration=10 * MS,
                call_site="app/async_views.py:18",
                on_event_loop=True,
            )
        )
        _http_req(journal, rid, "GET", "/api/loop-sql", start_ns=base, duration_ns=20 * MS, epoch_ms=_epoch(60 + i))
    for i in range(3):
        rid = next_rid()
        base = (90 + i) * 1_000 * MS
        journal.offer(
            _rest(
                rid,
                "GET",
                "billing.example.test",
                "/v1/quotes",
                completed=base + 35 * MS,
                duration=30 * MS,
                client_type="requests",
                on_event_loop=True,
            )
        )
        _http_req(journal, rid, "GET", "/api/loop-http", start_ns=base, duration_ns=40 * MS, epoch_ms=_epoch(90 + i))

    # 8. transaction-across-remote-call (listed OBSERVED): 3 requests with tx + connection + 45 ms outbound HTTP
    for i in range(3):
        rid = next_rid()
        base = (100 + i) * 1_000 * MS
        journal.offer(_tx(rid, "app/checkout.py:51", start=base + 1 * MS, end=base + 60 * MS, orm_session=True))
        journal.offer(
            {
                "source": "connection",
                "epochMillis": _epoch(100 + i),
                "requestId": rid,
                "dataSource": "default",
                "checkoutNanos": base + 1 * MS,
                "durationNanos": 59 * MS,
                "waitNanos": None,
                "statements": 1,
                "failed": False,
            }
        )
        journal.offer(
            _sql(
                rid,
                "UPDATE orders SET status = ?",
                completed=base + 5 * MS,
                call_site="app/checkout.py:52",
                sql_effect="write",
            )
        )
        journal.offer(
            _rest(rid, "POST", "payments.example.test", "/v1/charge", completed=base + 55 * MS, duration=45 * MS)
        )
        _http_req(journal, rid, "POST", "/api/tx-remote", start_ns=base, duration_ns=65 * MS, epoch_ms=_epoch(100 + i))

    # 9. gc-inflated-latency (unlisted by default): OBSERVED route (11 requests: 1 cold + 10 warm) + INSUFFICIENT route
    journal.offer(
        {
            "source": "gc",
            "epochMillis": _epoch(120),
            "durationNanos": 120 * MS,
            "startNanos": 120_000 * MS,
            "generation": 2,
            "shorterCollections": 4,
        }
    )
    for i in range(11):
        rid = next_rid()
        base = (120 + i) * 1_000 * MS
        slow_paused = i in (9, 10)
        extra = (
            {gc_pauses.PAUSES: 1, gc_pauses.PAUSE_NANOS: 120 * MS, gc_pauses.OLDEST_GENERATION: 2}
            if slow_paused
            else {gc_pauses.PAUSES: 0}
        )
        _http_req(
            journal,
            rid,
            "GET",
            "/api/gc-route",
            start_ns=base,
            duration_ns=(250 if slow_paused else 15) * MS,
            epoch_ms=_epoch(120 + i),
            extra=extra,
        )
    for i in range(3):
        rid = next_rid()
        base = (140 + i) * 1_000 * MS
        extra = (
            {gc_pauses.PAUSES: 1, gc_pauses.PAUSE_NANOS: 50 * MS, gc_pauses.OLDEST_GENERATION: 1}
            if i > 0
            else {gc_pauses.PAUSES: 0}
        )
        _http_req(
            journal,
            rid,
            "GET",
            "/api/gc-few",
            start_ns=base,
            duration_ns=80 * MS,
            epoch_ms=_epoch(140 + i),
            extra=extra,
        )


def _seed_nine_kinds_journal() -> RuntimeJournal:
    """Populate a real RuntimeJournal with deterministic events triggering all nine new insight kinds."""
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=5_000, masker=Masker(Exposure.MASKED, True))
    seq = itertools.count(1)

    def next_rid() -> str:
        return f"{next(seq):016x}"

    _seed_orm_kinds(journal, next_rid)
    _seed_runtime_kinds(journal, next_rid)
    return journal


def _normalize_insights_report(report: dict[str, Any]) -> dict[str, Any]:
    out = dict(report)
    if isinstance(out.get("window"), dict):
        win = dict(out["window"])
        if isinstance(win.get("runId"), str):
            win["runId"] = "00000000000000000000000000000001"
        for key in ("firstEventAt", "lastEventAt"):
            if isinstance(win.get(key), int):
                win[key] = 1_700_000_000_000
        out["window"] = win
    return out


def _capture_findings() -> dict[str, Any]:
    journal = _seed_nine_kinds_journal()
    service = InsightsService(journal, pool_lookups=None)
    report = _normalize_insights_report(service.report())
    evidence: dict[str, Any] = {}
    for obs in report["observations"]:
        kind = str(obs["kind"])
        key = f"{kind}:{obs['subject']}"
        if kind in {
            "slow-flush",
            "orm-auto-flush",
            "large-persistence-context",
            "connection-reacquisition",
            "readonly-candidate-transaction",
            "work-after-response",
            "event-loop-blocking",
            "transaction-across-remote-call",
            "gc-inflated-latency",
        }:
            evidence[key] = service.insight(str(obs["id"]))
    return {"report": report, "evidence": evidence}


def _capture_sources_off_and_unobserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # 1. rest-client source off in SHARPIT_RUNTIME_JOURNAL_SOURCES
    journal_no_rest = RuntimeJournal(sources=tuple(s for s in JOURNAL_SOURCES if s not in ("rest-client", "ai")))
    rest_off = _normalize_insights_report(InsightsService(journal_no_rest).report())

    # 2. rest-client "not observed": client method displaced (unarmed) AND lost event counted as dropped
    journal_dropped = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal_dropped.count_dropped(outbound.SOURCE, 2)
    rest_dropped = _normalize_insights_report(InsightsService(journal_dropped).report())

    journal_unarmed = RuntimeJournal(sources=JOURNAL_SOURCES)
    rest_unarmed = _normalize_insights_report(
        InsightsService(journal_unarmed, producing=lambda src: src != outbound.SOURCE).report()
    )

    # 3. gc free-threaded & gc callback removed (via real FastAPI install + insights_service)
    def run_gc_state(*, free_threaded: bool, remove_cb: bool) -> dict[str, Any]:
        app = FastAPI()

        @app.get("/ping")
        def ping() -> dict[str, bool]:
            return {"ok": True}

        with monkeypatch.context() as mp:
            if free_threaded:
                mp.setattr(gc_pauses, "free_threaded", lambda: True)
            handle = install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path / "st"))
            try:
                if remove_cb and gc_pauses.installed():
                    for cb in list(gc.callbacks):
                        if getattr(cb, "__module__", "") == gc_pauses.__name__:
                            gc.callbacks.remove(cb)
                with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
                    client.get("/ping")
                    raw = _normalize_insights_report(insights_service(handle.context).report())
                    raw["observations"] = [
                        {
                            **obs,
                            "sentence": re.sub(r"\d+(?:\.\d+)? ms", "2.0 ms", str(obs["sentence"])),
                            "exemplarRequestIds": [
                                f"{i + 1:016x}" for i in range(len(obs.get("exemplarRequestIds", [])))
                            ],
                        }
                        for obs in raw["observations"]
                    ]
                    return raw
            finally:
                handle.uninstall_capture()

    gc_free_threaded = run_gc_state(free_threaded=True, remove_cb=False)
    gc_removed = run_gc_state(free_threaded=False, remove_cb=True)

    # 4. sql-trace panel disabled
    sql_panel_off = _normalize_insights_report(
        InsightsService(RuntimeJournal(sources=JOURNAL_SOURCES), panel_enabled=lambda p: p != "sql-trace").report()
    )

    return {
        "restClientOff": rest_off,
        "restClientDroppedNotObserved": rest_dropped,
        "restClientUnarmed": rest_unarmed,
        "gcFreeThreaded": gc_free_threaded,
        "gcCallbackRemoved": gc_removed,
        "sqlTracePanelOff": sql_panel_off,
    }


def _without_column_labels(sql: str) -> str:
    """SQLAlchemy 2.0 labels the columns when it loads an expired object again (``items.id AS items_id``). What 2.1 and
    later write is compared as it is."""
    if not sa.__version__.startswith("2.0."):
        return sql
    return re.sub(r"\b(\w+)\.(\w+) AS \1_\2\b", r"\1.\2", sql)


def _normalize_timeline_item(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    item = dict(raw)
    item["offsetMillis"] = idx + 1
    if isinstance(item.get("durationMicros"), int):
        item["durationMicros"] = 2_000
    if item.get("thread") is not None:
        item["thread"] = "MainThread"
    if item.get("source") == "transaction" and isinstance(item.get("label"), str):
        item["label"] = re.sub(r":\d+\b", ":1", item["label"])
    if item.get("source") == "sql" and isinstance(item.get("label"), str):
        item["label"] = _without_column_labels(item["label"])
    return item


def _normalize_micros_dict(
    raw: dict[str, Any], keys: tuple[str, ...], value: int, *, positive_only: bool
) -> dict[str, Any]:
    out = dict(raw)
    for key in keys:
        cur = out.get(key)
        if isinstance(cur, int) and (not positive_only or cur > 0):
            out[key] = value
    return out


def _normalize_journal_profile(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(data)
    if isinstance(out.get("requestId"), str) and _HEX16.fullmatch(out["requestId"]):
        out["requestId"] = "0000000000000001"
    if isinstance(out.get("startedAt"), int):
        out["startedAt"] = 1_700_000_000_000
    if isinstance(out.get("durationMicros"), int):
        out["durationMicros"] = 45_000
    out["timeline"] = [_normalize_timeline_item(raw, idx) for idx, raw in enumerate(out.get("timeline", []))]
    if isinstance(out.get("orm"), dict):
        out["orm"] = _normalize_micros_dict(
            out["orm"],
            ("statementMicros", "flushMicros", "autoFlushMicros", "unknownFlushMicros"),
            1_500,
            positive_only=True,
        )
    if isinstance(out.get("routeComparison"), dict):
        out["routeComparison"] = _normalize_micros_dict(
            out["routeComparison"], ("p50Micros", "p95Micros", "durationMicros"), 45_000, positive_only=False
        )
    if isinstance(out.get("touched"), dict):
        touched = dict(out["touched"])
        touched["transactions"] = [re.sub(r":\d+\b", ":1", t) for t in touched.get("transactions", [])]
        out["touched"] = touched
    return out


def _capture_timelines(tmp_path: Path) -> dict[str, Any]:
    # 1. Real FastAPI + SQLAlchemy ORM + httpx.Client (MockTransport) outbound call
    sqla.detach_all()
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = sa.create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    _Base.metadata.create_all(engine)
    session_factory = orm.sessionmaker(bind=engine)
    app = FastAPI()

    @app.post("/order-flow")
    def order_flow() -> dict[str, bool]:
        with session_factory() as session:
            first = _Item(name="widget")
            session.add(first)
            # Query triggers an auto-flush before SELECT
            loaded = session.execute(sa.select(_Item)).scalars().all()
            second = _Item(name="gadget")
            session.add(second)
            session.flush()
            session.commit()
            assert first.id is not None
            assert second.id is not None
            assert len(loaded) >= 1
        with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(201))) as client:
            client.post("https://inventory.example.test/v1/items/42")
        return {"ok": True}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        state_dir=str(tmp_path / "state"),
        http_exchanges_expose_request_id_header=True,
    )
    _OPEN.append((handle, engine))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        rid = client.post("/order-flow").headers["x-sharpit-request-id"]
        live_profile = client.get(f"{API}/activity/request/{rid}").json()
        live_journal = _normalize_journal_profile(client.get(f"{API}/activity/request/{rid}/journal").json())

    live_profile["request"]["id"] = "0000000000000001"
    live_profile["request"]["requestId"] = "0000000000000001"
    if isinstance(live_profile["request"].get("traceId"), str):
        live_profile["request"]["traceId"] = "0000000000000001"
    live_profile["request"]["timestamp"] = "2026-01-01T00:00:00.000Z"
    live_profile["request"]["durationMs"] = 45
    live_profile["request"]["responseHeaders"] = [
        {**h, "values": ["0000000000000001"]} if h.get("name") == "x-sharpit-request-id" else h
        for h in live_profile["request"].get("responseHeaders", [])
    ]
    live_profile["sql"] = []
    live_profile["sqlGroups"] = [
        {
            **g,
            "sql": _without_column_labels(g["sql"]),
            "totalDurationMillis": 2 * g["executions"],
            "maxDurationMillis": 2,
            "callSites": ["app.py:1"],
        }
        for g in live_profile["sqlGroups"]
    ]
    live_profile["timing"] = {
        "totalMs": 45,
        "sqlMs": 6,
        "sqlCount": live_profile["timing"]["sqlCount"],
        "sqlPercent": 13.33,
    }

    # 2. Incomplete ORM session + unknown-origin flush (via real RequestJournalProfiles)
    j_inc = RuntimeJournal(sources=JOURNAL_SOURCES)
    j_inc.offer(
        _orm(
            "0000000000000002",
            incomplete=True,
            flushes=1,
            unknown_flushes=1,
            entities=None,
            entities_lower_bound=True,
            flush_timeline=[{"offsetNanos": 2 * MS, "durationNanos": None, "auto": None, "entities": 1}],
        )
    )
    _http_req(
        j_inc,
        "0000000000000002",
        "POST",
        "/api/incomplete-orm",
        start_ns=1_000 * MS,
        duration_ns=20 * MS,
        epoch_ms=1_700_000_000_000,
    )
    orm_incomplete = RequestJournalProfiles(j_inc).profile("0000000000000002")

    # 3. GC pauses retained & evicted (via real RequestJournalProfiles)
    j_gc = RuntimeJournal(sources=JOURNAL_SOURCES)
    j_gc.offer(
        {
            "source": "gc",
            "epochMillis": 1_700_000_000_010,
            "durationNanos": 3 * MS,
            "collector": "Generation 2",
            "gcId": 8,
            "cause": "allocation threshold",
        }
    )
    _http_req(
        j_gc,
        "0000000000000003",
        "GET",
        "/api/with-gc",
        start_ns=1_000 * MS,
        duration_ns=40 * MS,
        epoch_ms=1_700_000_000_000,
        extra={
            "resources": {
                "availability": "UNAVAILABLE",
                "unmeasuredReason": "UNSUPPORTED",
                "cpuNanos": 0,
                "allocatedBytes": 0,
                "segments": 0,
                "unmeasuredSegments": 0,
                "gcPauses": 2,
                "gcPauseRanges": [{"collector": "Generation 2", "afterId": 7, "lastId": 9}],
                "gcPauseRangesTruncated": False,
            }
        },
    )
    gc_pauses_profile = RequestJournalProfiles(j_gc).profile("0000000000000003")

    # 4. Repeated identical and masked ("******") events (proves keyed lists never collide)
    j_rep = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.MASKED, True))
    for i in range(3):
        j_rep.offer(
            _rest(
                "0000000000000004",
                "GET",
                "api.example.test",
                "/v1/items/{…}",
                completed=(5 + i) * MS,
                duration=2 * MS,
                status=200,
            )
        )
        j_rep.offer(
            {
                "source": "log",
                "epochMillis": 1_700_000_000_001 + i,
                "requestId": "0000000000000004",
                "level": "WARNING",
                "logger": "app.auth",
                "template": "token=secret-value-repeated",
            }
        )
    _http_req(
        j_rep,
        "0000000000000004",
        "GET",
        "/api/repeated",
        start_ns=1_000 * MS,
        duration_ns=20 * MS,
        epoch_ms=1_700_000_000_000,
    )
    repeated_masked = RequestJournalProfiles(j_rep).profile("0000000000000004")

    # 5. Empty timeline when no child work happened vs when child source panels are disabled
    j_empty = RuntimeJournal(sources=JOURNAL_SOURCES)
    _http_req(
        j_empty,
        "0000000000000005",
        "GET",
        "/api/empty",
        start_ns=1_000 * MS,
        duration_ns=5 * MS,
        epoch_ms=1_700_000_000_000,
    )
    empty_no_work = RequestJournalProfiles(j_empty).profile("0000000000000005")
    empty_panels_disabled = RequestJournalProfiles(
        j_rep, panel_enabled=lambda panel: panel == "http-exchanges"
    ).profile("0000000000000004")

    return {
        "outboundAndOrmProfile": live_profile,
        "outboundAndOrmJournal": live_journal,
        "ormIncompleteJournal": orm_incomplete,
        "gcPausesJournal": gc_pauses_profile,
        "repeatedMaskedJournal": repeated_masked,
        "emptyNoWorkJournal": empty_no_work,
        "emptyPanelsDisabledJournal": empty_panels_disabled,
    }


def capture_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return {
        "findings": _capture_findings(),
        "sources": _capture_sources_off_and_unobserved(tmp_path / "sources", monkeypatch),
        "timelines": _capture_timelines(tmp_path / "timelines"),
    }


def test_the_insights_and_timeline_pages_are_tested_with_the_answers_of_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Control time for deterministic capture in live FastAPI routes
    readings = itertools.count()

    def now_ns() -> int:
        return 1_700_000_000_000_000_000 + next(readings) * MS

    monkeypatch.setattr(time, "time_ns", now_ns)
    monkeypatch.setattr(time, "time", lambda: now_ns() / 1e9)
    monkeypatch.setattr(time, "perf_counter_ns", now_ns)

    actual = capture_all(tmp_path, monkeypatch)
    if os.environ.get("SHARPIT_WRITE_UI_FIXTURES"):
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(json.dumps(actual, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert actual == json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
