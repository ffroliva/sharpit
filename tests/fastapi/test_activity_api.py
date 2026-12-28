"""Live Activity endpoints, ``get_live_activity`` and the activity tick stream end to end (F4, spec §7.4, §13.2).

Derived cases: BootUI's oracle for the merge itself is ported in ``tests/engine/capture/test_activity.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
from examples.fastapi_sample.app import create_app
from fastapi.testclient import TestClient

from conftest import OpenStream, SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.activity import EVICTED, REPORT_KEYS
from sharpit.fastapi.adapter import SharpitHandle
from sharpit.fastapi.capture import CAPTURE_TOO_LATE_REASON

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api/activity"
_HANDLES: list[SharpitHandle] = []


@pytest.fixture(autouse=True)
def _uninstall() -> Iterator[None]:
    yield
    while _HANDLES:
        _HANDLES.pop().uninstall_capture()


def _app(**options: Any) -> tuple[FastAPI, SharpitHandle]:
    app = FastAPI()

    @app.get("/pets")
    def pets() -> list[str]:  # pyright: ignore[reportUnusedFunction]
        return ["rex"]

    @app.get("/boom")
    def boom() -> None:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError("boom")

    handle = install(app, **{"enabled": "ON", "show_banner": False, "stream_max_seconds": 0.05, **options})
    _HANDLES.append(handle)
    return app, handle


def _client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)


def _rpc(client: TestClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    return client.post("/sharpit/api/mcp", json=call).json()["result"]


def test_activity_feed_and_profile():
    app, _ = _app()
    client = _client(app)
    client.get("/pets")
    client.get("/boom")
    report = client.get(API).json()
    assert tuple(report) == REPORT_KEYS
    assert report["available"] is True
    requests = [e for e in report["entries"] if e["type"] == "REQUEST"]
    assert [(e["path"], e["status"], e["severity"]) for e in requests] == [
        ("/boom", 500, "ERROR"),
        ("/pets", 200, "OK"),
    ]
    exception = next(e for e in report["entries"] if e["type"] == "EXCEPTION")
    assert exception["parentId"] == requests[0]["id"]
    profile = client.get(f"{API}/request/{requests[0]['id']}").json()
    assert profile["available"] is True
    assert profile["request"]["path"] == "/boom"
    assert [e["exceptionClassName"] for e in profile["exceptions"]] == ["RuntimeError"]
    assert client.get(f"{API}/request/0123456789abcdef").json()["unavailableReason"] == EVICTED
    assert [e["type"] for e in client.get(API, params={"type": "REQUEST", "limit": 1}).json()["entries"]] == ["REQUEST"]


def test_activity_available_in_panels():
    app, _ = _app(panels={p: {"enabled": False} for p in ("http-exchanges", "exceptions", "sql-trace")})
    panel = next(p for p in _client(app).get("/sharpit/api/panels").json()["panels"] if p["id"] == "activity")
    assert (panel["available"], panel["unavailableReason"]) == (True, None)  # the middleware is the source (§13.1)


def test_activity_unavailable_when_installed_too_late():
    late = FastAPI()
    late.get("/host")(lambda: {})
    client = _client(late)
    assert client.get("/host").status_code == 200  # the middleware stack is built now
    _HANDLES.append(install(late, enabled="ON", show_banner=False, panels={"sql-trace": {"enabled": False}}))
    panel = next(p for p in client.get("/sharpit/api/panels").json()["panels"] if p["id"] == "activity")
    assert (panel["available"], panel["unavailableReason"]) == (True, None), "the journal records: D-available"
    assert client.get(API).json()["available"] is True
    assert client.get(API, params={"source": "buffers"}).json()["available"] is False


def test_activity_unavailable_when_installed_too_late_without_the_journal():
    # no BootUI test; D-available: the buffers alone decide while the journal does not record
    late = FastAPI()
    late.get("/host")(lambda: {})
    client = _client(late)
    assert client.get("/host").status_code == 200  # the middleware stack is built now
    _HANDLES.append(
        install(
            late,
            enabled="ON",
            show_banner=False,
            panels={"sql-trace": {"enabled": False}},
            runtime_journal_enabled=False,
        )
    )
    panel = next(p for p in client.get("/sharpit/api/panels").json()["panels"] if p["id"] == "activity")
    assert (panel["available"], panel["unavailableReason"]) == (False, CAPTURE_TOO_LATE_REASON)
    assert client.get(API).json()["available"] is False


def test_disabled_sql_trace_no_sql_rows():
    app, handle = _app(panels={"sql-trace": {"enabled": False}}, mcp_enabled="ON")
    assert handle.context.capture.sql_trace is None
    client = _client(app)
    client.get("/pets")
    for report in (client.get(API).json(), _rpc(client, "get_live_activity", {})["structuredContent"]):
        assert "sql" not in report["sources"]
        assert "SQL" not in report["typeCounts"]


def test_disabled_exceptions_no_exception_rows():
    app, _ = _app(panels={"exceptions": {"enabled": False}}, mcp_enabled="ON")
    client = _client(app)
    client.get("/boom")
    for report in (client.get(API).json(), _rpc(client, "get_live_activity", {})["structuredContent"]):
        assert "exceptions" not in report["sources"]
        assert "EXCEPTION" not in report["typeCounts"]
        assert [e["status"] for e in report["entries"]] == [500]


def test_disabled_http_exchanges_no_headers():
    app, _ = _app(panels={"http-exchanges": {"enabled": False}}, mcp_enabled="ON")
    client = _client(app)
    client.get("/pets", headers={"x-demo": "1"})
    assert client.get("/sharpit/api/http-exchanges").status_code == 403  # the panel's own route stays closed
    report = client.get(API, params={"source": "buffers", "limit": 5}).json()  # the journal gates http rows by panel
    rid = report["entries"][0]["id"]
    request = client.get(f"{API}/request/{rid}").json()["request"]
    assert (request["path"], request["requestHeaders"], request["responseHeaders"]) == ("/pets", [], [])


@pytest.mark.needs_sqlalchemy
def test_activity_alone_attaches_no_sql_listeners():
    pytest.importorskip("sqlalchemy")
    from sharpit.engine import sqla

    sqla.detach_all()  # earlier tests in this worker may have left contexts behind
    disabled = ("http-exchanges", "exceptions", "sql-trace")
    _app(panels={p: {"enabled": False} for p in disabled})
    attached = sqla.attached()
    assert not any(attached[e] for e in sqla.STATEMENT_EVENTS)


def test_new_request_ticks_activity_stream():
    app, _ = _app(stream_max_seconds=30)

    async def main() -> str:
        stream = OpenStream(app, f"{API}/stream")
        await asyncio.wait_for(stream.started.wait(), 5)
        await asyncio.sleep(0.05)  # subscribed
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": "/pets", "raw_path": b"/pets", "root_path": "", "query_string": b"",
            "headers": [(b"host", b"localhost")], "client": LOCAL, "server": ("localhost", 80),
        }  # fmt: skip
        await app(scope, receive, send)
        for _ in range(50):
            if "event: update" in stream.body:
                break
            await asyncio.sleep(0.02)
        stream.task.cancel()
        await asyncio.gather(stream.task, return_exceptions=True)
        return stream.body

    assert "event: update" in asyncio.run(main())


def test_get_live_activity_mcp_no_side_effects(no_side_effects: SideEffectGuard):
    app = create_app(show_banner=False, state_dir=str(no_side_effects.state_dir), mcp_enabled="ON")
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop connects a self-pipe socketpair once
    with _client(app) as client:
        client.get("/owners")
        no_side_effects.block_network()
        result = _rpc(client, "get_live_activity", {"limit": 10})
    assert result["isError"] is False
    assert [e["path"] for e in result["structuredContent"]["entries"] if e["type"] == "REQUEST"] == ["/owners"]
    assert no_side_effects.violations == []


def test_activity_journal_golden_parity():
    from golden import BOOTUI_FIXTURES_DIR, assert_parity

    app, handle = _app()
    with _client(app) as client:
        # recorded lists only sources with events (BootUI): give each source the golden counts one, as its app did
        journal = handle.context.capture.journal
        assert journal is not None
        golden = json.loads((BOOTUI_FIXTURES_DIR / "2.2.0" / "activity" / "journal.captured.json").read_text())
        for source in golden["recorded"]:
            assert journal.offer({"source": source}) is True
        resp = client.get(f"{API}/journal")
    assert resp.status_code == 200, "GET /activity/journal is served"
    assert_parity("activity", "journal", resp.json())
    assert resp.json()["enabled"] is True, "journal status reflects the allocated runtime journal"


def test_activity_journal_get_no_side_effects(no_side_effects: SideEffectGuard):
    app = create_app(show_banner=False, state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        response = client.get(f"{API}/journal")
    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert no_side_effects.violations == []


def test_activity_resources_golden_parity():
    from golden import assert_parity

    app, _ = _app()
    resp = _client(app).get(f"{API}/resources")
    assert resp.status_code == 200, "GET /activity/resources is served"
    assert_parity("activity", "resources", resp.json())
    assert resp.json()["available"] is False, "no resource track: memory keys stay null until U20"


def test_activity_journal_filters_warn_only_when_given():
    # supersedes test_activity_journal_filters_warn_on_the_buffer_feed, which assumed SQLAlchemy is installed
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    app, _ = _app()
    client = _client(app)
    client.get("/pets")
    for params in ({"route": "/pets"}, {"run": "r"}, {"requestId": "x"}, {"noRequest": "true"}):
        buffers = client.get(API, params={"source": "buffers", **params}).json()
        assert BUFFER_SOURCE_FILTERS in buffers["warnings"], params
    for params in ({}, {"noRequest": "false"}):
        buffers = client.get(API, params={"source": "buffers", **params}).json()
        assert BUFFER_SOURCE_FILTERS not in buffers["warnings"], params
    for params in ({"route": "/pets"}, {"run": "r"}, {"requestId": "x"}, {"noRequest": "true"}):
        served = client.get(API, params=params).json()
        assert BUFFER_SOURCE_FILTERS not in served["warnings"], f"the journal serves {params} by default"
        assert served["sources"] == ["Runtime journal"], params


def test_get_request_profile_mcp_tool():
    app, _ = _app(mcp_enabled="ON")
    client = _client(app)
    client.get("/pets")
    rid = next(e["id"] for e in client.get(API).json()["entries"] if e["type"] == "REQUEST")
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_request_profile"}}
    call["params"]["arguments"] = {"id": rid}
    body = client.post("/sharpit/api/mcp", json=call).json()
    assert "result" in body, body
    profile = body["result"]["structuredContent"]
    assert (profile["available"], profile["request"]["path"]) == (True, "/pets")


def test_activity_report_emits_origins_in_bootui_order():
    # ported: ReadableActivityPagesTests.durableFallbackFiltersOnlyVisibleRowsInMemoryWithoutChangingTheOverview
    app, _ = _app(mcp_enabled="ON")
    client = _client(app)
    client.get("/pets")
    expected_keys = [
        "available",
        "entries",
        "typeCounts",
        "kpis",
        "sources",
        "warnings",
        "pageInfo",
        "persistenceOption",
        "origins",
        "sampling",
    ]
    http_report = client.get(API).json()
    mcp_report = _rpc(client, "get_live_activity", {})["structuredContent"]
    for report in (http_report, mcp_report):
        assert list(report) == expected_keys
        assert report.get("origins") == []


def test_activity_journal_endpoint_emits_2_6_0_keys_and_32_hex_run_id():
    # ported: AbstractBootUiApiConformanceTest.runtimeJournalReportsOneShapeAndClearingItNeedsConfirmation
    expected_keys = [
        "enabled",
        "runId",
        "retainedEvents",
        "retainedBytes",
        "maxEvents",
        "maxBytes",
        "reservedEvents",
        "reservedCapacity",
        "evictedEvents",
        "bindingBound",
        "oldestRetainedAt",
        "queueDepth",
        "queueCapacity",
        "recorded",
        "dropped",
        "droppedEvents",
        "previousRuns",
        "previousRunsUnavailable",
        "agentEvidence",
        "offloadedEvents",
        "durableOffloadedThrough",
        "durableCaptureActive",
        "durableCaptureAccepted",
        "durableCapturePending",
        "durableCapturePendingBytes",
        "durableCaptureDropped",
        "durableCaptureQuarantined",
        "durableCaptureWatermark",
        "adaptiveSamplingActive",
        "samplingThresholdPerSecond",
        "sampledRequests",
        "unsampledRequests",
        "samplingAboveThreshold",
    ]
    added_values: dict[str, int | bool] = {
        "offloadedEvents": 0,
        "durableOffloadedThrough": 0,
        "durableCaptureActive": False,
        "durableCaptureAccepted": 0,
        "durableCapturePending": 0,
        "durableCapturePendingBytes": 0,
        "durableCaptureDropped": 0,
        "durableCaptureQuarantined": 0,
        "durableCaptureWatermark": 0,
        "adaptiveSamplingActive": False,
        "samplingThresholdPerSecond": 0,
        "sampledRequests": 0,
        "unsampledRequests": 0,
        "samplingAboveThreshold": False,
    }

    app_on, _ = _app()
    status_on = _client(app_on).get(f"{API}/journal").json()
    assert list(status_on) == expected_keys
    assert status_on["enabled"] is True
    assert isinstance(status_on["runId"], str)
    assert re.fullmatch(r"[0-9a-f]{32}", status_on["runId"])
    for key, expected in added_values.items():
        assert status_on.get(key) == expected
        assert type(status_on.get(key)) is type(expected)

    app_off, _ = _app(runtime_journal_enabled=False)
    status_off = _client(app_off).get(f"{API}/journal").json()
    assert list(status_off) == expected_keys
    assert status_off["enabled"] is False
    assert status_off["runId"] is None
    for key, expected in added_values.items():
        assert status_off.get(key) == expected
        assert type(status_off.get(key)) is type(expected)


def test_a_disabled_runtime_journal_allocates_nothing_and_reports_disabled():
    app, handle = _app(runtime_journal_enabled=False)
    with _client(app) as client:
        body = client.get(f"{API}/journal").json()
        names = {hook.name for hook in handle.context.capture.hooks.hooks()}
    assert handle.context.capture.journal is None
    assert "runtime-journal" not in names
    assert body["enabled"] is False
    assert body["recorded"] == {}


def test_get_live_activity_mcp_qualifiers_no_side_effects(no_side_effects: SideEffectGuard):
    app = FastAPI()

    @app.get("/orders/{order_id}")
    def get_order(order_id: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"orderId": order_id}

    @app.get("/pets")
    def get_pets() -> list[str]:  # pyright: ignore[reportUnusedFunction]
        return ["rex"]

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        mcp_enabled="ON",
        stream_max_seconds=0.05,
        state_dir=str(no_side_effects.state_dir),
    )
    _HANDLES.append(handle)
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get("/orders/7")
        client.get("/pets")
        no_side_effects.block_network()
        by_route = _rpc(client, "get_live_activity", {"query": "route:/orders/{order_id}"})
        durable = _rpc(client, "get_live_activity", {"query": "namespace:prod"})
    assert by_route["isError"] is False
    assert [e["path"] for e in by_route["structuredContent"]["entries"]] == ["/orders/7"]
    assert durable["isError"] is False
    assert durable["structuredContent"]["entries"] == []
    assert any(
        "durable" in w.lower() and "not available" in w.lower() for w in durable["structuredContent"]["warnings"]
    )
    assert no_side_effects.violations == []


def test_request_journal_disabled_panel_returns_403_and_enabled_serves_200(
    no_side_effects: SideEffectGuard,
) -> None:
    from sharpit.engine.guard import PANEL_ACCESS_DENIED

    app_off, _ = _app(panels={"activity": {"enabled": False}}, state_dir=str(no_side_effects.state_dir))
    app_on, _ = _app(panels={"activity": {"read_only": True}}, state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app_off) as client_off, _client(app_on) as client_on:
        no_side_effects.block_network()
        denied = client_off.get(f"{API}/request/r1/journal")
        allowed = client_on.get(f"{API}/request/r1/journal")
    assert denied.status_code == 403
    assert denied.json()["error"] == PANEL_ACCESS_DENIED
    assert denied.json()["panel"] == "activity"
    assert allowed.status_code == 200
    assert no_side_effects.violations == []


# ported: AbstractBootUiApiConformanceTest.requestJournalProfileKeepsOneShapeForAnUnknownAndARecordedRequest
def test_request_journal_profile_keeps_one_shape_for_unknown_and_recorded_request(
    no_side_effects: SideEffectGuard,
) -> None:
    from sharpit.engine.capture.request_journal import DTO_KEYS

    app, _ = _app(state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        unknown = client.get(f"{API}/request/conformance-unknown-request/journal")
        assert unknown.status_code == 200
        unknown_body = unknown.json()
        assert tuple(unknown_body) == DTO_KEYS
        assert unknown_body["available"] is False
        assert unknown_body["requestId"] == "conformance-unknown-request"
        assert unknown_body["baselineComparison"] is None

        no_side_effects.unblock_network()
        client.get("/pets")
        no_side_effects.block_network()
        entries = client.get(API).json()["entries"]
        rid = next(e["id"] for e in entries if e["type"] == "REQUEST")
        recorded = client.get(f"{API}/request/{rid}/journal")
    assert recorded.status_code == 200
    body = recorded.json()
    assert tuple(body) == DTO_KEYS
    assert body["available"] is True
    assert body["requestId"] == rid
    assert body["route"] == "GET /pets"
    assert isinstance(body["startedAt"], int)
    assert isinstance(body["durationMicros"], int)
    assert body["status"] == 200
    assert body["routeComparison"] is not None
    assert body["routeComparison"]["route"] == "GET /pets"
    assert body["authorizations"] == []
    assert body["baselineComparison"] is None
    assert no_side_effects.violations == []


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_request_journal_echoed_request_id_sanitization(
    exposure: str,
    no_side_effects: SideEffectGuard,
) -> None:
    from urllib.parse import quote

    secret = "_".join(("sk", "live", "0123456789abcdef0123456789"))
    token = "never-echo-auth-token"
    app, _ = _app(
        expose_values=exposure,
        authentication_token=token,
        state_dir=str(no_side_effects.state_dir),
    )
    raw_id = f"req\x01\x7f:{secret}:{token}:" + ("x" * 70)
    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        resp = client.get(f"{API}/request/{quote(raw_id, safe='')}/journal")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    if exposure != "FULL":
        assert secret not in json.dumps(body)
    assert token not in json.dumps(body)
    assert "\x01" not in json.dumps(body)
    assert "\x7f" not in json.dumps(body)
    if exposure == "METADATA_ONLY":
        assert body["requestId"] is None
    else:
        assert isinstance(body["requestId"], str)
        assert len(body["requestId"]) == 65
        assert body["requestId"].endswith("…")
    assert no_side_effects.violations == []


def _panel_enabled(panels: dict[str, Any], panel_id: str) -> bool:
    panel = panels.get(panel_id)
    return True if panel is None else bool(panel.enabled)


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_request_journal_route_matches_full_view_byte_for_byte(
    exposure: str,
    no_side_effects: SideEffectGuard,
) -> None:
    from sharpit.engine.capture.request_journal import profile_from_events

    secret = "_".join(("sk", "live", "0123456789abcdef0123456789"))
    app = FastAPI()

    @app.get("/reset/{item}")
    def reset_item(item: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"item": item}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        stream_max_seconds=0.05,
        expose_values=exposure,
        panels={"sql-trace": {"enabled": False}},
        state_dir=str(no_side_effects.state_dir),
    )
    _HANDLES.append(handle)
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get(f"/reset/{secret};sid=abc")
        entries = client.get(API).json()["entries"]
        rid = next(e["id"] for e in entries if e["type"] == "REQUEST")
        no_side_effects.block_network()
        resp = client.get(f"{API}/request/{rid}/journal")
    assert resp.status_code == 200
    journal = handle.context.capture.journal
    assert journal is not None
    status, records, horizon, evicted_traces, sequences = journal.request_profile_view(rid)
    panels = handle.context.settings.panels
    expected = profile_from_events(
        status,
        records,
        horizon,
        rid,
        masker=handle.context.masker,
        panel_enabled=lambda p: _panel_enabled(panels, p),
        evicted_request_of=evicted_traces.__contains__,
        sequences=sequences,
    )
    assert json.dumps(resp.json(), sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert no_side_effects.violations == []


@pytest.mark.parametrize("param", ["namespace", "application", "run", "instance"])
def test_request_journal_refuses_durable_archive_params(
    param: str,
    no_side_effects: SideEffectGuard,
) -> None:
    from sharpit.engine.capture.request_journal import DTO_KEYS

    app, _ = _app(state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get("/pets")
        entries = client.get(API).json()["entries"]
        rid = next(e["id"] for e in entries if e["type"] == "REQUEST")
        no_side_effects.block_network()
        refused = client.get(f"{API}/request/{rid}/journal", params={param: "prod"})
        blank = client.get(f"{API}/request/{rid}/journal", params={param: "   "})
    assert refused.status_code == 200
    body = refused.json()
    assert tuple(body) == DTO_KEYS
    assert body["available"] is False
    assert body["unavailableReason"] == "Durable journal archive settings are unavailable"
    assert body["requestId"] == rid
    assert blank.status_code == 200
    assert blank.json()["available"] is True
    assert no_side_effects.violations == []


def test_request_journal_durable_archive_refusal_sanitizes_echoed_id(
    no_side_effects: SideEffectGuard,
) -> None:
    app, _ = _app(expose_values="METADATA_ONLY", state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        resp = client.get(f"{API}/request/secret-id/journal", params={"namespace": "prod"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert body["unavailableReason"] == "Durable journal archive settings are unavailable"
    assert body["requestId"] is None
    assert no_side_effects.violations == []


@pytest.mark.parametrize("param", ["namespace", "application", "run", "instance"])
def test_request_journal_refuses_repeated_durable_archive_params(
    param: str,
    no_side_effects: SideEffectGuard,
) -> None:
    app, _ = _app(state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get("/pets")
        entries = client.get(API).json()["entries"]
        rid = next(e["id"] for e in entries if e["type"] == "REQUEST")
        no_side_effects.block_network()
        trailing_blank = client.get(f"{API}/request/{rid}/journal?{param}=prod&{param}=")
        leading_blank = client.get(f"{API}/request/{rid}/journal?{param}=&{param}=prod")
        all_blank = client.get(f"{API}/request/{rid}/journal?{param}=&{param}=%20%09")
    assert trailing_blank.status_code == 200
    assert trailing_blank.json()["available"] is False
    assert trailing_blank.json()["unavailableReason"] == "Durable journal archive settings are unavailable"
    assert leading_blank.status_code == 200
    assert leading_blank.json()["available"] is False
    assert leading_blank.json()["unavailableReason"] == "Durable journal archive settings are unavailable"
    assert all_blank.status_code == 200
    assert all_blank.json()["available"] is True
    assert no_side_effects.violations == []


@pytest.mark.parametrize("non_java_ws", ["\u00a0", "\u2007", "\u202f", "\u0085"])
def test_request_journal_refuses_non_java_whitespace_durable_params(
    non_java_ws: str,
    no_side_effects: SideEffectGuard,
) -> None:
    app, _ = _app(state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()
    with _client(app) as client:
        client.get("/pets")
        entries = client.get(API).json()["entries"]
        rid = next(e["id"] for e in entries if e["type"] == "REQUEST")
        no_side_effects.block_network()
        refused = client.get(f"{API}/request/{rid}/journal", params={"namespace": non_java_ws})
    assert refused.status_code == 200
    body = refused.json()
    assert body["available"] is False
    assert body["unavailableReason"] == "Durable journal archive settings are unavailable"
    assert body["requestId"] == rid
    assert no_side_effects.violations == []


# --- the journal feed over REST: source and the journal-only filters (Task 20; S7, S8, S10, S16) ---------------------

_JOURNAL = {"source": "journal"}


def _journal_app() -> tuple[FastAPI, SharpitHandle, TestClient]:
    """An app whose journal records /pets and /boom and one log event outside any request."""
    import time

    app, handle = _app()
    client = _client(app)
    client.get("/pets")
    client.get("/boom")
    journal = handle.context.capture.journal
    assert journal is not None
    outside = {"source": "log", "level": "ERROR", "logger": "app", "template": "outside", "thread": "worker-1"}
    assert journal.offer({**outside, "epochMillis": int(time.time() * 1000)}) is True
    return app, handle, client


def _rows(client: TestClient, **params: str) -> list[dict[str, Any]]:
    report = client.get(API, params={**_JOURNAL, **params}).json()
    assert report["sources"] == ["Runtime journal"]
    return report["entries"]


def test_activity_route_passes_source_route_run_request_id_and_no_request():
    # no BootUI test; covers LiveActivityController.java:924-936 and JournalActivityFeed.java:1326-1358 over REST
    _, handle, client = _journal_app()
    boom = next(e for e in _rows(client) if e["type"] == "REQUEST" and e["path"] == "/boom")
    by_request = _rows(client, requestId=boom["id"])
    assert {e["parentId"] or e["id"] for e in by_request} == {boom["id"]}
    assert len(by_request) > 1, "the request and its children"
    outside = _rows(client, noRequest="true")
    assert [e["type"] for e in outside if "outside" in e["summary"]] == ["LOG"]
    assert all(e["type"] != "REQUEST" and e["parentId"] is None for e in outside)
    assert {e["path"] for e in _rows(client, route="GET /pets") if e["type"] == "REQUEST"} == {"/pets"}
    other = client.get(API, params={**_JOURNAL, "run": "another-run"}).json()
    assert other["entries"] == []
    assert other["typeCounts"] == client.get(API, params=_JOURNAL).json()["typeCounts"]
    assert _rows(client, run=handle.context.run_id), "the current run's rows"


def test_an_unknown_source_over_rest_is_400_with_the_error_body():
    # no BootUI test; covers LiveActivityController.java:815-821,924-930
    app, _ = _app()
    response = _client(app).get(API, params={"source": "disk"})
    assert response.status_code == 400
    assert response.json() == {"error": "Unknown Live Activity feed source 'disk'. Valid sources: buffers, journal."}


def test_a_request_row_opens_its_profile_through_the_activity_request_route():
    # no BootUI test; S7: a REQUEST row's id is the request id the exchange and the journal share
    _, _, client = _journal_app()
    newest = next(e for e in _rows(client) if e["type"] == "REQUEST")
    assert newest["profileable"] is True
    profile = client.get(f"{API}/request/{newest['id']}").json()
    assert profile["available"] is True
    assert profile["request"]["path"] == newest["path"]


def test_blank_query_parameters_are_not_journal_only_filters():
    # no BootUI test; covers BlankStrings.blankToNullTrimmed and JournalActivityReports.hasJournalOnlyFilter
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    _, _, client = _journal_app()
    blanks = {"route": " ", "run": "", "requestId": "\t", "noRequest": " "}
    assert _rows(client, **blanks) == _rows(client)
    for source in ({}, {"source": "buffers"}):
        warnings = client.get(API, params={**source, **blanks}).json()["warnings"]
        assert BUFFER_SOURCE_FILTERS not in warnings, source
    warned = client.get(API, params={"source": "buffers", "noRequest": " TRUE "}).json()["warnings"]
    assert BUFFER_SOURCE_FILTERS in warned


def test_the_window_sentence_is_on_a_filtered_mcp_read_only(monkeypatch: pytest.MonkeyPatch):
    # adapted from: McpAgentViews.java:249-256,283-293 (`filtered && searched < retained`) and
    # JournalActivityReports.java:114-120 (the REST journal report carries no warning);
    # counted in ring events (D-warning)
    from sharpit.engine.capture import activity_feed

    app, _ = _app(mcp_enabled="ON")
    client = _client(app)
    for _ in range(3):
        client.get("/pets")
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 2)  # the ring is longer than either window
    monkeypatch.setattr(activity_feed, "TEXT_WINDOW_EVENTS", 2)

    def windowed(report: dict[str, Any]) -> list[str]:
        return [w for w in report["warnings"] if w.startswith("Searched the newest 2 of ")]

    for query in ("REQUEST", "pets", "route:/pets"):
        assert len(windowed(_rpc(client, "get_live_activity", {"query": query})["structuredContent"])) == 1, query
    assert windowed(_rpc(client, "get_live_activity", {})["structuredContent"]) == []
    for params in ({}, {"type": "REQUEST"}, {"q": "pets"}, {"route": "/pets"}):
        assert windowed(client.get(API, params=params).json()) == [], params


def test_no_request_binds_as_spring_binds_a_boolean():
    # adapted from: LiveActivityController.java:609 (`@RequestParam boolean noRequest`, default false), bound by
    # Spring's StringToBooleanConverter: true, on, yes, 1 and false, off, no, 0, case-insensitive; blank is unset
    _, _, client = _journal_app()
    everything = _rows(client)
    outside = _rows(client, noRequest="true")
    assert len(outside) < len(everything), "positive control: the filter drops the request rows"
    for value in ("on", "YES", "1", " On "):
        assert _rows(client, noRequest=value) == outside, value
    for value in ("false", "OFF", "no", "0", ""):
        assert _rows(client, noRequest=value) == everything, value


def test_an_unparsable_no_request_is_ignored_with_a_warning():
    # adapted from: LiveActivityController.java:609; Spring answers 400 for a value StringToBooleanConverter rejects,
    # with a body the contract does not record, so the value is ignored and a warning says so (D-norequest)
    from sharpit.engine.capture.activity import BUFFER_SOURCE_FILTERS

    ignored = "The noRequest filter was ignored: its value is not true, false, on, off, yes, no, 1 or 0."
    _, _, client = _journal_app()
    assert _rows(client, noRequest="maybe") == _rows(client)
    for source in ({}, {"source": "buffers"}):
        warnings = client.get(API, params={**source, "noRequest": "maybe"}).json()["warnings"]
        assert ignored in warnings, source
        assert BUFFER_SOURCE_FILTERS not in warnings, source
        assert "maybe" not in " ".join(warnings), "the value is not echoed"
    assert ignored not in client.get(API, params={"noRequest": "true"}).json()["warnings"]


def test_characterization_a_journal_exception_row_carries_its_store_group_over_rest():
    # no BootUI test; covers JournalRowDetails.java:103-121 (D-details): the store's message and location
    _, handle, client = _journal_app()
    store = handle.context.capture.exceptions
    assert store is not None
    group = store.report()["groups"][0]
    assert group["message"], "positive control: the store holds the /boom group's message"
    row = next(e for e in _rows(client) if e["type"] == "EXCEPTION")
    assert row["summary"].endswith(f": {group['message']}")
    assert row["detail"] == group["location"]


def test_characterization_the_journal_feed_over_rest_has_no_side_effects(no_side_effects: SideEffectGuard):
    app = create_app(show_banner=False, state_dir=str(no_side_effects.state_dir))
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop connects a self-pipe socketpair once
    with _client(app) as client:
        client.get("/owners")
        no_side_effects.block_network()
        reads = [
            client.get(API, params={**_JOURNAL, **params}).json()
            for params in ({}, {"route": "GET /owners"}, {"q": "owners"}, {"noRequest": "true"}, {"run": "x"})
        ]
    assert reads[0]["sources"] == ["Runtime journal"]
    assert [e["path"] for e in reads[0]["entries"] if e["type"] == "REQUEST"] == ["/owners"]
    assert no_side_effects.violations == []
