"""Live Activity and the request profile (F4, spec §7.4): a read-time merge of F1-F3.

Ported from BootUI ``LiveActivityAssembler`` (severities, summaries, percentiles, typeCounts before filtering),
``LiveActivityService`` (``since``/``type``/``severity`` filters, ``effectiveLimit``, ``perMinute``) and
``RequestProfileAssembler`` / ``SqlTraceGrouping`` (profile timing and per-request groups). Correlation is by
sharpit's request id (spec §9) instead of BootUI's trace id.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from sharpit.engine import sqla
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.capture.activity import (
    ENTRY_KEYS,
    EVICTED,
    KPI_KEYS,
    PROFILE_KEYS,
    REPORT_KEYS,
    activity_report,
    request_profile,
)
from sharpit.engine.capture.exceptions import ExceptionStore
from sharpit.engine.capture.exchanges import DTO_KEYS, HttpExchangeBuffer, exchange_row
from sharpit.engine.capture.sqltrace import SqlTraceRecorder
from sharpit.engine.capture.streams import ChangeStream
from sharpit.engine.collectors.health import health_service
from sharpit.engine.context import SharpitContext
from sharpit.engine.spi import AppInfo, ProviderInfo, RouteInfo
from sharpit.engine.sqltext import Dialect
from sharpit.settings import load_settings


@pytest.fixture(autouse=True)
def _sqlalchemy_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorder is fed directly here; SQL Trace is a source only while SQLAlchemy is imported (§7.4)."""
    monkeypatch.setattr(sqla, "unavailable_reason", lambda: None)


ACTIVATION = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())
HEADER = [(b"x-demo", b"1")]


class _Introspector:
    def app_info(self) -> AppInfo:
        return AppInfo("demo", "FastAPI", "0.115.0", None)

    def routes(self) -> list[RouteInfo]:
        return []

    def providers(self) -> list[ProviderInfo]:
        return []


def _ctx(*, sql: bool = True, exceptions: bool = True, **options: Any) -> SharpitContext:
    settings = load_settings({"config_scan": False, **options}, {})
    ctx = SharpitContext(settings, ACTIVATION, _Introspector())
    capture = ctx.capture
    capture.exchanges = HttpExchangeBuffer(200)
    if exceptions:
        capture.exceptions = ExceptionStore(100, 25, 50, ctx.masker, application=lambda: None)
    if sql:
        capture.sql_trace = SqlTraceRecorder(ctx.masker, slow_query_threshold_millis=100)
    return ctx


def _request(
    ctx: SharpitContext,
    rid: str,
    *,
    status: int = 200,
    duration_ms: int = 5,
    ago_ms: int = 1000,
    path: str = "/x",
    method: str = "GET",
    route: str | None = None,
    sampled: bool = True,
) -> None:
    started = time.time_ns() - ago_ms * 1_000_000
    assert ctx.capture.exchanges is not None
    ctx.capture.exchanges.add(
        exchange_row(
            ctx.masker,
            request_id=rid,
            started_epoch_ns=started,
            method=method,
            path=path,
            query_string=b"",
            status=status,
            duration_ms=duration_ms,
            size=0,
            client=None,
            user=None,
            request_headers=HEADER,
            response_headers=HEADER,
            finished_epoch_ns=started + duration_ms * 1_000_000,
            route=route,
            sampled=sampled,
        )
    )


def _sql(ctx: SharpitContext, rid: str | None, sql: str = "select * from pets where id = 1", **kw: Any) -> None:
    assert ctx.capture.sql_trace is not None
    fields: dict[str, Any] = {
        "duration_ns": 2_000_000,
        "thread": "t",
        "connection_id": None,
        "dialect": Dialect.POSTGRESQL,
        **kw,
    }
    ctx.capture.sql_trace.record(sql, request_id=rid, **fields)


def _raise(ctx: SharpitContext, rid: str | None, exc_cls: type[Exception] = ValueError) -> None:
    from sharpit.engine.capture.correlation import RequestInfo

    assert ctx.capture.exceptions is not None
    info = RequestInfo(rid, "c", "GET", "/x", "app:x", 0, None) if rid else None
    try:
        raise exc_cls("boom")
    except exc_cls as exc:
        ctx.capture.exceptions.record(exc, "request", info, "t")


def _report(ctx: SharpitContext, **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"type": None, "severity": None, "since": None, "limit": None, "q": None, **kw}
    return activity_report(ctx, **args)


def test_merge_ordered_by_time():
    ctx = _ctx()
    _request(ctx, "r1", ago_ms=50)
    time.sleep(0.002)
    _sql(ctx, "r1")
    time.sleep(0.002)
    _raise(ctx, "r1")
    report = _report(ctx)
    assert tuple(report) == REPORT_KEYS
    assert [e["type"] for e in report["entries"]] == ["EXCEPTION", "SQL", "REQUEST"]
    stamps = [e["timestamp"] for e in report["entries"]]
    assert stamps == sorted(stamps, reverse=True)
    assert report["typeCounts"] == {"EXCEPTION": 1, "SQL": 1, "REQUEST": 1}
    assert (report["pageInfo"], report["persistenceOption"]) == (None, None)
    assert report["sources"] == ["requests", "exceptions", "sql"]


def test_parent_id_on_sql_and_exception_rows():
    ctx = _ctx()
    _request(ctx, "r1")
    _sql(ctx, "r1")
    _sql(ctx, "gone")  # its request is not in the buffer: no parent to nest under
    _raise(ctx, "r1")
    by_type: dict[str, list[dict[str, Any]]] = {}
    for entry in _report(ctx)["entries"]:
        by_type.setdefault(entry["type"], []).append(entry)
    request = by_type["REQUEST"][0]
    assert (request["id"], request["correlationId"], request["parentId"], request["profileable"]) == (
        "r1",
        "r1",
        None,
        True,
    )
    assert sorted((e["correlationId"], e["parentId"]) for e in by_type["SQL"]) == [("gone", None), ("r1", "r1")]
    exception = by_type["EXCEPTION"][0]
    assert (exception["parentId"], exception["correlationId"], exception["profileable"]) == ("r1", "r1", False)
    assert exception["id"].startswith("exc-")
    assert all(e["id"].startswith("sql-") for e in by_type["SQL"])


def test_n_plus_one_flags_request_and_group():
    ctx = _ctx(activity_n_plus_one_threshold=3)
    _request(ctx, "r1")
    _request(ctx, "r2")
    for n in range(3):
        _sql(ctx, "r1", f"select * from owners where id = {n}", call_site="app:list_pets:12")
    for n in range(2):
        _sql(ctx, "r2", f"select * from owners where id = {n}")
    for n in range(3):
        _sql(ctx, "r2", f"update owners set seen = {n}")  # not a SELECT: never N+1
    flags = {e["id"]: e["sqlNPlusOneSuspected"] for e in _report(ctx)["entries"] if e["type"] == "REQUEST"}
    assert flags == {"r1": True, "r2": False}
    groups = request_profile(ctx, "r1")["sqlGroups"]
    assert [(g["sql"], g["executions"], g["potentialNPlusOne"], g["callSites"]) for g in groups] == [
        ("select * from owners where id = ?", 3, True, ["app:list_pets:12"])
    ]
    other = request_profile(ctx, "r2")["sqlGroups"]
    assert [(g["category"], g["executions"], g["potentialNPlusOne"]) for g in other] == [
        ("UPDATE", 3, False),
        ("SELECT", 2, False),
    ]


def test_request_profile_groups_by_the_row_dialect():
    """MySQL's ``#`` opens a comment: the group drops it, read as the row's dialect says, not as the generic scan.

    Captured parameters keep the row's text raw, so the grouping is the first read of it.
    """
    ctx = _ctx(activity_n_plus_one_threshold=3, sql_trace_capture_parameters=True)
    _request(ctx, "r1")
    for n in range(3):
        _sql(ctx, "r1", f"select * from owners # by name\nwhere id = {n}", dialect=Dialect.MYSQL_FAMILY)
    groups = request_profile(ctx, "r1")["sqlGroups"]
    assert [(g["sql"], g["executions"]) for g in groups] == [("select * from owners where id = ?", 3)]


def test_keyless_sqlite_activity_groups_by_masked_text_without_an_identity():
    ctx = _ctx(activity_n_plus_one_threshold=3)
    _request(ctx, "r1")
    for _ in range(9):
        _sql(ctx, "r1", "SELECT id FROM t WHERE a = 7", dialect=Dialect.SQLITE)
    [group] = request_profile(ctx, "r1")["sqlGroups"]
    assert (group["sql"], group["executions"], group["potentialNPlusOne"]) == ("SELECT id FROM t WHERE a = ?", 9, True)
    assert "id" not in group


@pytest.mark.parametrize(
    ("status", "duration_ms", "expected"),
    [(503, 5, "ERROR"), (500, 5000, "ERROR"), (404, 5000, "WARN"), (200, 1000, "SLOW"), (200, 999, "OK")],
)
def test_severity_rules_requests(status: int, duration_ms: int, expected: str):
    ctx = _ctx()
    _request(ctx, "r1", status=status, duration_ms=duration_ms)
    assert _report(ctx)["entries"][0]["severity"] == expected


def test_severity_rules():
    # ported: LiveActivityAssembler.toSqlEntry / toExceptionEntry / requestSeverity
    ctx = _ctx()
    _sql(ctx, None, "select 1", duration_ns=150_000_000)  # slow (threshold 100 ms)
    _sql(ctx, None, "select 2")
    _sql(ctx, None, "select 3", error=RuntimeError("no such table"), success=False)
    _raise(ctx, None)
    entries = _report(ctx)["entries"]
    assert sorted((e["type"], e["severity"]) for e in entries) == [
        ("EXCEPTION", "ERROR"),
        ("SQL", "ERROR"),
        ("SQL", "OK"),
        ("SQL", "SLOW"),
    ]
    failed = next(e for e in entries if e["type"] == "SQL" and e["severity"] == "ERROR")
    assert (failed["summary"], failed["detail"]) == ("select ?", "no such table")
    exception = next(e for e in entries if e["type"] == "EXCEPTION")
    assert exception["summary"] == "ValueError: boom"


def test_limit_zero_means_cap():
    ctx = _ctx(activity_max_entries=3)
    for n in range(5):
        _request(ctx, f"r{n}", ago_ms=100 - n)
    assert len(_report(ctx, limit=0)["entries"]) == 3
    assert len(_report(ctx, limit=None)["entries"]) == 3
    assert len(_report(ctx, limit=2)["entries"]) == 2
    assert len(_report(ctx, limit=50)["entries"]) == 3
    assert _report(ctx, limit=2)["typeCounts"] == {"REQUEST": 5}  # counted before the cap, as BootUI


def test_since_type_severity_and_q_filters():
    ctx = _ctx()
    _request(ctx, "old", ago_ms=5000, path="/pets")
    _request(ctx, "new", ago_ms=10, status=500, path="/owners")
    _sql(ctx, "new", "select * from owners")
    entries = _report(ctx)["entries"]
    old_ts = next(e["timestamp"] for e in entries if e["id"] == "old")
    assert [e["id"] for e in _report(ctx, since=old_ts)["entries"] if e["type"] == "REQUEST"] == ["new"]
    assert {e["type"] for e in _report(ctx, type="sql")["entries"]} == {"SQL"}
    assert [e["id"] for e in _report(ctx, severity="error")["entries"]] == ["new"]
    assert [e["id"] for e in _report(ctx, q="PETS")["entries"]] == ["old"]


def test_until_cursor_ignored():
    # BootUI's until/cursor/pageSize belong to persistence; sharpit's signature has no such parameters
    import inspect

    params = {"ctx", "type", "severity", "since", "limit", "q", "route", "run"}
    params |= {"source", "request_id", "no_request", "window_warning"}
    assert set(inspect.signature(activity_report).parameters) == params


def test_kpis_p50_p95_and_nulls():
    ctx = _ctx()
    for n, duration in enumerate([10, 20, 30, 40, 1000]):
        _request(ctx, f"r{n}", duration_ms=duration, status=500 if n == 0 else 200, path=f"/p{n}")
    _sql(ctx, "r1", duration_ns=7_000_000)
    _raise(ctx, "r1")
    kpis = _report(ctx)["kpis"]
    assert tuple(kpis) == KPI_KEYS
    assert (kpis["p50LatencyMs"], kpis["p95LatencyMs"]) == (30, 1000)
    assert (kpis["slowestEndpoint"], kpis["slowestEndpointMs"]) == ("/p4", 1000)
    assert (kpis["errorRatePercent"], kpis["activeExceptionCount"], kpis["slowestQueryMs"]) == (20.0, 1, 7)
    assert kpis["healthStatus"] is None
    nulls = (
        "heapUsedBytes",
        "heapMaxBytes",
        "cacheHitRatioPercent",
        "restCallErrorRatePercent",
        "restCallP95LatencyMs",
    )
    assert all(kpis[k] is None for k in nulls)
    assert kpis["scheduledTaskFailureCount"] == 0
    empty = _report(_ctx())["kpis"]
    assert (empty["requestsPerMinute"], empty["p50LatencyMs"], empty["slowestQueryMs"]) == (0.0, None, None)


def _minute_apart(ctx: SharpitContext, *, capacity: int, routine: int) -> dict[str, Any]:
    """The KPIs of one slow statement and ``routine`` later ones: an hour after it, all within one second."""
    recorder = ctx.capture.sql_trace = SqlTraceRecorder(ctx.masker, max_entries=capacity)
    _sql(ctx, None, "select slow", duration_ns=2_000_000_000)
    recorder.rows()[0]["timestamp"] -= 3_600_000_000_000
    now = time.time_ns()
    for n in range(routine):
        _sql(ctx, None)
        recorder.rows()[-1]["timestamp"] = now + n * 1_000_000
    return _report(ctx)["kpis"]


def test_the_statement_rate_leaves_out_a_statement_kept_only_by_the_reserve():
    # 8 slots: the slow statement in one of the reserved ones, and the 7 newest, which make 420 a minute
    assert _minute_apart(_ctx(), capacity=8, routine=20)["sqlPerMinute"] == 420.0


def test_the_slowest_statement_is_the_one_kept_by_the_reserve():
    assert _minute_apart(_ctx(), capacity=8, routine=20)["slowestQueryMs"] == 2000


def test_the_statement_rate_counts_a_slow_statement_when_none_was_dropped():
    assert _minute_apart(_ctx(), capacity=8, routine=7)["sqlPerMinute"] == round(8 / 60, 2)


def test_activity_kpi_health_status_from_cache():
    # spec §7.4 / §7.8: healthStatus is the last cached Health root; the activity report never runs a check
    ctx = _ctx()
    assert _report(ctx)["kpis"]["healthStatus"] is None  # no Health service built yet: none is built here either
    assert ctx.peek("health") is None
    service = health_service(ctx)
    assert _report(ctx)["kpis"]["healthStatus"] is None  # built, never checked
    service._last = {"status": "DOWN"}  # pyright: ignore[reportPrivateUsage]
    assert _report(ctx)["kpis"]["healthStatus"] == "DOWN"


def test_active_exception_count_counts_open_groups_only():
    ctx = _ctx()
    _raise(ctx, None)
    store = ctx.capture.exceptions
    assert store is not None
    store.set_status(store.report()["groups"][0]["id"], "RESOLVED")
    assert _report(ctx)["kpis"]["activeExceptionCount"] == 0


def test_background_task_sql_approximate():
    ctx = _ctx()
    _request(ctx, "r1", ago_ms=1000, duration_ms=5)  # finished a second ago
    _sql(ctx, "r1")  # recorded now, after the response went out: a BackgroundTasks statement
    profile = request_profile(ctx, "r1")
    assert profile["sqlCorrelationApproximate"] is True
    assert any("after the response" in n for n in profile["notes"])
    ctx2 = _ctx()
    _request(ctx2, "r1", ago_ms=0, duration_ms=60_000)  # still running when the statement finished
    _sql(ctx2, "r1")
    assert request_profile(ctx2, "r1")["sqlCorrelationApproximate"] is False


def test_request_profile_timing_and_exceptions():
    ctx = _ctx()
    _request(ctx, "r1", duration_ms=10, ago_ms=0)
    _sql(ctx, "r1", duration_ns=4_000_000)
    _sql(ctx, "other")
    _raise(ctx, "r1")
    profile = request_profile(ctx, "r1")
    assert tuple(profile) == PROFILE_KEYS
    assert (profile["available"], profile["unavailableReason"], profile["trace"], profile["security"]) == (
        True,
        None,
        None,
        [],
    )
    assert tuple(profile["request"]) == DTO_KEYS
    assert profile["request"]["requestHeaders"]
    assert len(profile["sql"]) == 1
    assert profile["sql"][0]["traceId"] == "r1"
    assert profile["timing"] == {"totalMs": 10, "sqlMs": 4, "sqlCount": 1, "sqlPercent": 40.0}
    assert [(e["exceptionClassName"], e["source"]) for e in profile["exceptions"]] == [("ValueError", "request")]
    assert tuple(profile["exceptions"][0]) == (
        "exceptionClassName", "message", "location", "timestamp", "thread", "handler", "source",
        "bindingDiagnostics", "bindingDiagnosticsTruncated",
    )  # fmt: skip


def test_evicted_request_profile():
    ctx = _ctx()
    profile = request_profile(ctx, "nope")
    assert tuple(profile) == PROFILE_KEYS
    assert (profile["available"], profile["unavailableReason"]) == (False, EVICTED)
    assert EVICTED == "Request is no longer in the buffer"
    assert (profile["request"], profile["sql"], profile["timing"], profile["notes"]) == (None, [], None, [])


def test_sql_source_off_without_sqlalchemy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sqla, "unavailable_reason", lambda: sqla.UNAVAILABLE)
    ctx = _ctx()
    report = _report(ctx)
    assert "sql" not in report["sources"]
    assert report["warnings"] == [f"SQL: {sqla.UNAVAILABLE}"]


def test_disabled_sql_trace_no_sql_rows():
    ctx = _ctx(sql=False)
    _request(ctx, "r1")
    report = _report(ctx)
    assert "SQL" not in report["typeCounts"]
    assert "sql" not in report["sources"]
    profile = request_profile(ctx, "r1")
    assert (profile["sql"], profile["sqlGroups"]) == ([], [])


def test_disabled_exceptions_no_exception_rows():
    ctx = _ctx(exceptions=False)
    _request(ctx, "r1")
    report = _report(ctx)
    assert "EXCEPTION" not in report["typeCounts"]
    assert "exceptions" not in report["sources"]
    assert report["kpis"]["activeExceptionCount"] == 0
    assert request_profile(ctx, "r1")["exceptions"] == []


def test_disabled_http_exchanges_no_headers():
    ctx = _ctx(panels={"http-exchanges": {"enabled": False}})
    _request(ctx, "r1")
    assert [e["type"] for e in _report(ctx)["entries"]] == ["REQUEST"]
    request = request_profile(ctx, "r1")["request"]
    assert (request["requestHeaders"], request["responseHeaders"]) == ([], [])


def test_shape_keys_match_bootui():
    # ported: ActivityEntryDto, ActivityKpiDto, LiveActivityReport, RequestProfileDto
    assert ENTRY_KEYS == (
        "id", "type", "timestamp", "severity", "summary", "detail", "durationMs", "correlationId", "method", "path",
        "status", "thread", "profileable", "parentId", "securedPrincipal", "sqlNPlusOneSuspected", "badges",
        "exceptionGroupId",
    )  # fmt: skip
    assert KPI_KEYS == (
        "requestsPerMinute", "errorRatePercent", "p50LatencyMs", "p95LatencyMs", "slowestEndpoint",
        "slowestEndpointMs", "activeExceptionCount", "sqlPerMinute", "slowestQueryMs", "healthStatus",
        "heapUsedBytes", "heapMaxBytes", "cacheHitRatioPercent", "scheduledTaskFailureCount",
        "restCallErrorRatePercent", "restCallP95LatencyMs", "latencySampleCount", "slowestEndpointRoute",
        "slowestEndpointRouteId", "slowestEndpointRouteSource",
    )  # fmt: skip
    assert REPORT_KEYS == (
        "available", "entries", "typeCounts", "kpis", "sources", "warnings", "pageInfo", "persistenceOption", "origins",
        "sampling",
    )  # fmt: skip
    # BootUI v2.5.0 RequestProfileDto.java:35-51 plus sharpit childrenSampled
    assert PROFILE_KEYS == (
        "available", "unavailableReason", "request", "sql", "sqlGroups", "sqlCorrelationApproximate", "exceptions",
        "security", "trace", "timing", "notes", "restCalls", "cacheAccesses", "sections", "correlationTiers",
        "approximate", "childrenSampled",
    )  # fmt: skip
    ctx = _ctx()
    _request(ctx, "r1")
    _sql(ctx, "r1")
    _raise(ctx, "r1")
    assert all(tuple(e) == ENTRY_KEYS for e in _report(ctx)["entries"])


@pytest.mark.asyncio
async def test_fan_in_forwards_source_ticks() -> None:
    target = ChangeStream()
    source = ChangeStream()
    source.forward_to(target)
    subscription = target.subscribe(asyncio.get_running_loop())
    try:
        source.signal()  # ticks reach the fan-in even when nobody subscribes to the source
        await asyncio.wait_for(anext(subscription), timeout=1)
    except TimeoutError:
        forwarded = False
    else:
        forwarded = True
    finally:
        subscription.close()
    assert forwarded, "a source tick must reach the target subscription"


def test_request_profile_emits_2_2_0_keys_and_get_request_profile_tool():
    # ported: LiveActivityServiceTests.requestProfileIncludes220Collections (BootUI 2.2.0 RequestProfileDto)
    from sharpit.engine.tools import TOOLS

    ctx = _ctx()
    _request(ctx, "r1")
    profile = request_profile(ctx, "r1")
    added = {k: profile.get(k, "missing") for k in ("restCalls", "cacheAccesses", "sections", "correlationTiers")}
    assert added == dict.fromkeys(added, []), "the 2.2.0 collections are empty lists"
    assert profile.get("approximate") is False
    assert request_profile(ctx, "gone").get("approximate") is False, "the unavailable profile has every key"
    tools = {t.name: t for t in TOOLS}
    assert "get_request_profile" in tools, "the 2.2.0 request profile tool"
    tool = tools["get_request_profile"]
    assert (tool.panel, tool.action, tool.input_schema["required"]) == ("activity", False, ["id"])


def test_activity_buffer_source_emits_warning_on_journal_only_filters():
    # ported: LiveActivityControllerTests.warnsWhenJournalFiltersUsedAgainstBuffers
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    ctx = _ctx()
    _request(ctx, "r1")
    warned = _report(ctx, route="/pets")["warnings"]
    assert BUFFER_SOURCE_FILTERS in warned, "journal-only filters on the buffer feed say they do not apply"
    assert BUFFER_SOURCE_FILTERS not in _report(ctx)["warnings"]
    assert BUFFER_SOURCE_FILTERS == (
        "The route, run, request id, and no-request filters apply to the feed rendered from the runtime journal "
        "(source=journal); this feed comes from the panel buffers."
    )


def test_live_activity_report_emits_origins_after_persistence_option():
    # ported: ReadableActivityPagesTests.durableFallbackFiltersOnlyVisibleRowsInMemoryWithoutChangingTheOverview
    import json
    from pathlib import Path

    golden_path = Path(__file__).resolve().parents[2] / "fixtures" / "bootui" / "2.3.0" / "activity" / "captured.json"
    golden_keys = list(json.loads(golden_path.read_text(encoding="utf-8")))
    expected_keys = [*golden_keys, "origins", "sampling"]

    ctx = _ctx()
    _request(ctx, "r1")
    report = _report(ctx)
    assert list(report) == expected_keys
    assert report.get("origins") == []
    assert report.get("sampling") is None


def test_the_buffer_fallback_ignores_route_and_run_with_the_verbatim_warning():
    # no BootUI test; covers LiveActivityController.java:937-948: without a journal the default feed is the buffers,
    # which take type, severity and since only; route and run are ignored and named in a warning
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    ctx = _ctx()
    _request(ctx, "r1", path="/x/7", method="GET", route="/x/{id}")
    _sql(ctx, "r1", "select 1")
    _request(ctx, "r2", path="/y", method="GET", route="/y")
    assert ctx.capture.journal is None
    everything = _report(ctx)
    assert len(everything["entries"]) == 3
    assert everything["warnings"] == []
    for filters in ({"route": "GET /x/{id}"}, {"route": "/missing"}, {"run": ctx.run_id}, {"run": "other-run"}):
        report = _report(ctx, **filters)
        assert report["entries"] == everything["entries"], filters
        assert report["warnings"] == [BUFFER_SOURCE_FILTERS], filters


# --- the feed source: the runtime journal or the panel buffers (Task 19; S11, S16, S16b-d) ---------------------------

_UNKNOWN = "Unknown Live Activity feed source '{}'. Valid sources: buffers, journal."
_SECRET = "f3c9a1d07b2e4c58"  # a value the masker hides after a secret keyword


def _journal_ctx(**options: Any) -> SharpitContext:
    """A context whose journal records one request and whose exchange buffer holds another."""
    from sharpit.engine.capture.journal import RuntimeJournal

    ctx = _ctx(**options)
    journal = ctx.capture.journal = RuntimeJournal(masker=ctx.masker, run_id=ctx.run_id)
    assert journal.offer(
        {
            "source": "http",
            "method": "GET",
            "path": "/journal",
            "status": 200,
            "durationNanos": 1_000_000,
            "epochMillis": int(time.time() * 1000) - 500,
            "requestId": "j1",
            "thread": "worker-1",
        }
    )
    _request(ctx, "b1", path="/buffers")
    return ctx


def _unknown(ctx: SharpitContext, source: str) -> str:
    from sharpit.engine.paging import BadRequest

    with pytest.raises(BadRequest) as raised:
        _report(ctx, source=source)
    return str(raised.value)


def test_an_unknown_feed_source_is_a_400_with_the_verbatim_text():
    # no BootUI test; covers ActivityFeedSource.java:34-44 and LiveActivityController.java:924-930
    ctx = _ctx()
    assert _unknown(ctx, " disk ") == _UNKNOWN.format("disk")


def test_the_echoed_feed_source_is_masked_stripped_of_control_characters_and_cut_at_64_characters():
    # no BootUI test; D-echo: masked first, then stripped of control characters, then cut at 64 characters
    ctx = _ctx()
    assert _unknown(ctx, "disk") == _UNKNOWN.format("disk"), "a clean value still echoes"
    masked = _unknown(ctx, f"password={_SECRET}")
    assert _SECRET not in masked
    assert masked == _UNKNOWN.format("password=******")
    split = _unknown(ctx, f"pass\x00word={_SECRET}")  # stripping joins the keyword after the first mask
    assert _SECRET not in split
    assert _unknown(ctx, "di\x07s\x1bk") == _UNKNOWN.format("disk")
    assert _unknown(ctx, "x" * 100) == _UNKNOWN.format("x" * 64)


def test_the_echoed_feed_source_under_metadata_only_is_a_fixed_text_without_the_value():
    # no BootUI test; D-echo under METADATA_ONLY: mask_text returns None (masking.py:617-620)
    ctx = _ctx(expose_values="METADATA_ONLY")
    message = _unknown(ctx, "disk")
    assert message == "Unknown Live Activity feed source. Valid sources: buffers, journal."
    assert "None" not in message


def test_source_buffers_serves_the_buffer_feed():
    # ported: JournalActivityReportsTests.theConfiguredFeedSourceIsTheJournalAndBuffersFailsWithItsReplacement
    from sharpit.engine.capture.activity import parse_feed_source

    ctx = _journal_ctx()
    assert parse_feed_source("buffers", ctx.masker) == "buffers", "a request may still ask for the panel buffers"
    report = _report(ctx, source="buffers")
    assert [e["id"] for e in report["entries"]] == ["b1"]
    assert report["sources"] == ["requests", "exceptions", "sql"]
    assert report["warnings"] == []


def test_source_journal_serves_the_journal_feed(no_side_effects: Any):
    # ported: JournalActivityReportsTests.journalOnlyFiltersAreRecognizedAndTheFeedSourceParsesStrictly
    from sharpit.engine.capture.activity import parse_feed_source
    from sharpit.engine.capture.activity_feed import FeedFilter

    ctx = _journal_ctx()
    assert parse_feed_source(" Journal ", ctx.masker) == "journal"
    assert parse_feed_source("", ctx.masker) is None
    assert parse_feed_source(None, ctx.masker) is None
    assert not FeedFilter.of(type="SQL", severity="ERROR", since=5).journal_only
    assert FeedFilter.of(no_request="true").journal_only
    report = _report(ctx, source="journal")
    assert [e["summary"] for e in report["entries"]] == ["GET /journal → 200"]
    assert report["sources"] == ["Runtime journal"]
    assert report["entries"][0]["id"] == "j1"
    assert no_side_effects.violations == []


def test_a_feed_without_a_journal_falls_back_to_buffers_with_the_unavailable_warning():
    # ported: JournalActivityReportsTests.aDisabledJournalReportsItselfUnavailable
    from sharpit.engine.capture.activity import JOURNAL_UNAVAILABLE

    ctx = _ctx()
    _request(ctx, "b1")
    assert ctx.capture.journal is None
    asked = _report(ctx, source="journal")
    assert JOURNAL_UNAVAILABLE in asked["warnings"]
    assert asked["entries"] == _report(ctx)["entries"]
    assert [e["id"] for e in asked["entries"]] == ["b1"]
    assert JOURNAL_UNAVAILABLE not in _report(ctx)["warnings"], "only when source=journal was asked"
    assert JOURNAL_UNAVAILABLE not in _report(ctx, source="buffers")["warnings"]
    assert JOURNAL_UNAVAILABLE == (
        "The runtime journal does not record (SHARPIT_RUNTIME_JOURNAL_ENABLED=false), so this feed comes from the "
        "panel buffers."
    )


def test_journal_only_filters_on_the_buffer_feed_carry_the_verbatim_warning():
    # no BootUI test; covers LiveActivityController.java:939-950 (S16c)
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS, JOURNAL_UNAVAILABLE

    ctx = _ctx()
    _request(ctx, "b1")
    assert _report(ctx, source="journal", route="GET /x")["warnings"] == [JOURNAL_UNAVAILABLE, BUFFER_SOURCE_FILTERS]
    assert _report(ctx, source="buffers", request_id="b1")["warnings"] == [BUFFER_SOURCE_FILTERS]
    assert _report(ctx, source="buffers", no_request="true")["warnings"] == [BUFFER_SOURCE_FILTERS]
    assert _report(ctx, source="buffers", run=ctx.run_id)["warnings"] == [BUFFER_SOURCE_FILTERS]
    assert _report(ctx, source="buffers", route=" ", no_request="false")["warnings"] == []


def _metadata_only(source: str | None) -> None:
    from sharpit.engine.capture.activity import METADATA_ONLY_BUFFERS

    ctx = _journal_ctx(expose_values="METADATA_ONLY")
    report = _report(ctx, source=source)
    assert METADATA_ONLY_BUFFERS in report["warnings"]
    assert report["entries"] == _report(ctx, source="buffers")["entries"]
    assert [e["id"] for e in report["entries"]] == ["b1"]
    assert METADATA_ONLY_BUFFERS not in _report(ctx, source="buffers")["warnings"]
    assert METADATA_ONLY_BUFFERS == (
        "The runtime journal withholds its events under metadata-only exposure, so Live Activity is showing the "
        "buffers."
    )
    control = _report(_journal_ctx(), source=source)  # positive control: MASKED serves the journal rows
    assert [e["id"] for e in control["entries"]] == ["j1"]
    assert METADATA_ONLY_BUFFERS not in control["warnings"]


def test_metadata_only_serves_the_buffer_feed_with_a_warning():
    # no BootUI test; D-metadata, S4: the journal feed reads nothing under METADATA_ONLY
    _metadata_only("journal")


def test_metadata_only_serves_the_buffer_feed_with_a_warning_by_default():
    # no BootUI test; D-metadata, S4: the default is the journal
    _metadata_only(None)


def test_source_buffers_ignores_journal_only_filters_and_adds_the_verbatim_warning():
    # no BootUI test; covers LiveActivityController.java:937-948: the buffer feed takes type, severity and since only
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    ctx = _ctx()
    _request(ctx, "r1", path="/x", route="/x", ago_ms=2000)
    _request(ctx, "r2", path="/y", route="/y")
    by_default = _report(ctx, route="GET /x")  # no journal: the default is the buffers, as BootUI's fallback
    assert [e["id"] for e in by_default["entries"]] == ["r2", "r1"]
    assert by_default["warnings"] == [BUFFER_SOURCE_FILTERS]
    by_route = _report(ctx, source="buffers", route="GET /x")
    assert [e["id"] for e in by_route["entries"]] == ["r2", "r1"]
    assert by_route["warnings"] == [BUFFER_SOURCE_FILTERS]
    other_run = _report(ctx, source="buffers", run="other-run")
    assert [e["id"] for e in other_run["entries"]] == ["r2", "r1"]


def test_the_journal_feed_report_is_available_when_the_journal_records():
    # no BootUI test; covers JournalActivityReports.java:114-125
    ctx = _journal_ctx(sql=False, exceptions=False)
    ctx.capture.exchanges = None
    assert _report(ctx, source="buffers")["available"] is False, "positive control: no buffer serves the feed"
    by_default = _report(ctx)  # the journal serves the default while it records (D-source)
    assert by_default["sources"] == ["Runtime journal"]
    assert by_default["entries"] == _report(ctx, source="journal")["entries"]
    report = _report(ctx, source="journal")
    assert list(report) == list(REPORT_KEYS)
    assert report["available"] is True
    assert report["warnings"] == []
    assert len(report["entries"]) == 1


def test_characterization_the_journal_report_carries_the_cached_health_status():
    # no BootUI test; covers JournalActivityReports.java:114-118: the KPIs carry the cached health status
    ctx = _journal_ctx()
    assert _report(ctx, source="journal")["kpis"]["healthStatus"] is None
    health_service(ctx)._last = {"status": "DOWN"}  # pyright: ignore[reportPrivateUsage]
    report = _report(ctx, source="journal")
    assert report["sources"] == ["Runtime journal"]
    assert report["kpis"]["healthStatus"] == "DOWN"


@pytest.mark.parametrize(("source", "exposure"), [("buffers", "MASKED"), (None, "METADATA_ONLY")])
def test_buffer_feed_percentiles_rates_and_warning_leave_out_unsampled_requests(
    source: str | None, exposure: str
) -> None:
    # no BootUI test; sharpit applies the journal feed's sampling rules to the buffer feed as well
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings

    ctx = _ctx(expose_values=exposure)
    sampler = RequestSampler(SamplingSettings())
    for i in range(10):
        sampler.sample("GET", "/fast")
        _request(ctx, f"s{i}", status=200, duration_ms=10, ago_ms=2000 - i, path="/fast", route="/fast")
    for i in range(90):
        _request(ctx, f"u{i}", status=500, duration_ms=900, ago_ms=1000 - i, path="/slow", route="/slow", sampled=False)
    sampler.unsampled = 90
    ctx.capture.journal = RuntimeJournal(masker=ctx.masker, run_id=ctx.run_id, sampler=sampler)
    _sql(ctx, "s0", "select 1")
    report = _report(ctx, source=source)
    kpis = report["kpis"]
    assert kpis["p50LatencyMs"] == 10
    assert kpis["p95LatencyMs"] == 10
    assert kpis["latencySampleCount"] == 10
    assert kpis["errorRatePercent"] == 0.0
    assert kpis["slowestEndpointMs"] == 900
    assert kpis["requestsPerMinute"] is None
    assert kpis["sqlPerMinute"] is None
    assert (
        "Adaptive sampling kept 10 of 100 requests since the application started; of the others routine requests and "
        "their work are not listed, and the rates per minute are not known."
    ) in report["warnings"]


@pytest.mark.parametrize(("source", "exposure"), [("buffers", "MASKED"), (None, "METADATA_ONLY")])
@pytest.mark.parametrize("kept_unsampled", [True, False], ids=["only-unsampled-kept", "none-retained"])
def test_buffer_feed_error_rate_is_null_when_no_sampled_request_is_retained(
    source: str | None, exposure: str, kept_unsampled: bool
) -> None:
    # no BootUI test; sharpit nulls rates when sampling left requests out and no sampled exchange is retained
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings

    ctx = _ctx(expose_values=exposure)
    sampler = RequestSampler(SamplingSettings())
    sampler.unsampled = 2
    if kept_unsampled:
        _request(ctx, "u0", status=500, duration_ms=900, path="/fail", route="/fail", sampled=False)
    ctx.capture.journal = RuntimeJournal(masker=ctx.masker, run_id=ctx.run_id, sampler=sampler)
    report = _report(ctx, source=source)
    kpis = report["kpis"]
    assert kpis["requestsPerMinute"] is None
    assert kpis["sqlPerMinute"] is None
    assert kpis["errorRatePercent"] is None
    assert kpis["p50LatencyMs"] is None
    assert kpis["latencySampleCount"] == 0
    assert kpis["slowestEndpointMs"] == (900 if kept_unsampled else None)
    assert (
        "Adaptive sampling kept 0 of 2 requests since the application started; of the others routine requests and "
        "their work are not listed, and the rates per minute are not known."
    ) in report["warnings"]
