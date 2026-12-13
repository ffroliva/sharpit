from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.fastapi import adapter
from sharpit.fastapi.capture import wiring_of


def _client(**options: object) -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, **options)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), follow_redirects=False)


def test_low_footprint_toggle_refused_read_only() -> None:
    # ported: McpDispatcherTests.lowFootprintUsesLiveMemoryPolicyForAllControlsWithoutInvokingRefusedActions
    response = _client(panels={"live-memory": {"read_only": True}}).post(
        "/sharpit/api/live-memory/footprint", json={"enabled": True}
    )
    assert response.status_code == 403
    assert response.json()["reason"] == "Panel is read-only via SHARPIT_PANELS_LIVE_MEMORY_READ_ONLY=true"


def test_low_footprint_route_obeys_authentication_guard() -> None:
    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        authentication_token="a" * 32,
        allow_non_localhost=True,
    )
    client = TestClient(app, base_url="http://localhost", client=("10.0.0.5", 50000))
    response = client.get("/sharpit/api/live-memory/footprint")
    assert response.status_code == 401


def test_low_footprint_status_has_bootui_dto_keys(no_side_effects: SideEffectGuard) -> None:
    no_side_effects.unblock_network()
    with _client(state_dir=str(no_side_effects.state_dir)) as client:
        no_side_effects.block_network()
        response = client.get("/sharpit/api/live-memory/footprint")
    assert response.status_code == 200
    assert set(response.json()) == {"active", "sinceEpochMillis", "agentAttached", "components", "warnings", "offload"}
    assert no_side_effects.violations == []


def test_live_memory_footprint_uses_bootui_route_and_status_dto() -> None:
    # ported: LiveMemoryControllerTests.footprintRoutesToggleLowFootprintModeAndProjectTheStatus
    with _client() as client:
        response = client.get("/sharpit/api/live-memory/footprint")
        assert response.status_code == 200
        assert set(response.json()) == {
            "active",
            "sinceEpochMillis",
            "agentAttached",
            "components",
            "warnings",
            "offload",
        }
        fixture = Path(__file__).parents[1] / "fixtures/bootui/2.3.0/live-memory/footprint.captured.json"
        assert response.json() == json.loads(fixture.read_text(encoding="utf-8"))
        assert client.get("/sharpit/api/low-footprint").status_code == 404


def test_live_memory_footprint_post_toggles_from_enabled_body() -> None:
    # ported: LiveMemoryControllerTests.footprintRoutesToggleLowFootprintModeAndProjectTheStatus
    with _client() as client:
        enabled = client.post("/sharpit/api/live-memory/footprint", json={"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["active"] is True
        assert enabled.json()["offload"] == {"gcRequested": True}
        assert set(enabled.json()) == {
            "active",
            "sinceEpochMillis",
            "agentAttached",
            "components",
            "warnings",
            "offload",
        }
        disabled = client.post("/sharpit/api/live-memory/footprint", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["active"] is False


def test_enabling_low_footprint_clears_each_capture_panel_feed() -> None:
    from sharpit.engine.capture.traces import span_buffer
    from sharpit.engine.sqltext import Dialect

    app = FastAPI()
    app.add_api_route("/seed", lambda: {"ok": True})
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        panels={
            name: {"enabled": True}
            for name in (
                "activity",
                "exceptions",
                "http-exchanges",
                "log-tail",
                "security-logs",
                "sql-trace",
                "traces",
                "transactions",
            )
        },
    )
    ctx = handle.context
    ctx.capture.security_logs.add("TEST", None, {}, None)
    ctx.capture.log_tail.append(
        {
            "timestamp": "now",
            "level": "INFO",
            "logger": "test",
            "message": "entry",
            "thread": "test",
            "messageOmitted": False,
        }
    )
    ctx.capture.exceptions.record(ValueError("entry"), "test", None, "test")
    ctx.capture.sql_trace.record(
        "SELECT 1", duration_ns=1_000, thread="test", connection_id=None, dialect=Dialect.SQLITE
    )
    ctx.capture.transactions.begin(1, parent=None, method="test", thread="test", trace_id=None, connection_id=None)
    span_buffer(ctx).add(object())

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        client.get("/seed")
        enabled = client.post("/sharpit/api/live-memory/footprint", json={"enabled": True})

        assert enabled.status_code == 200
        assert client.get("/sharpit/api/http-exchanges").json()["total"] == 0
        assert client.get("/sharpit/api/activity").json()["entries"] == []
        assert client.get("/sharpit/api/security-logs").json()["events"] == []
        assert client.get("/sharpit/api/log-tail/recent").json() == []
        assert client.get("/sharpit/api/sql-trace/insights").json()["window"]["retainedStatements"] == 0
        assert client.get("/sharpit/api/sql-trace/insights").json()["capturing"] is False
        assert client.get("/sharpit/api/traces").json()["retained"] == 0
        assert client.get("/sharpit/api/transactions").json()["entries"] == []


def test_free_on_idle_suspends_and_resumes_capture_in_lifespan(monkeypatch) -> None:
    import sharpit.fastapi.install as install_module

    now = [10.0]
    trackers = []
    original_tracker = install_module.IdleTracker

    def make_tracker(*args, **kwargs):
        tracker = original_tracker(*args, **kwargs, clock=lambda: now[0])
        trackers.append(tracker)
        return tracker

    monkeypatch.setattr(install_module, "IdleTracker", make_tracker)
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        free_on_idle_enabled=True,
        free_on_idle_timeout="50ms",
    )
    service = handle.context.peek("low-footprint")
    assert service is not None
    assert trackers[0].lock is service.lock
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert "sharpit-free-on-idle" in {thread.name for thread in threading.enumerate()}
        now[0] += 1
        trackers[0].check()
        wiring = wiring_of(handle.context)
        assert wiring is not None
        assert wiring.suspended_hooks
        denied = client.get("/sharpit/api/live-memory/footprint", headers={"Sec-Fetch-Site": "cross-site"})
        assert denied.status_code == 403
        assert wiring.suspended_hooks
        assert client.get("/sharpit/api/live-memory/footprint").json()["active"] is False
        assert wiring.suspended_hooks == set()
    assert "sharpit-free-on-idle" not in {thread.name for thread in threading.enumerate()}


def test_free_on_idle_disabled_starts_no_thread() -> None:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, free_on_idle_enabled=False)
    with TestClient(app):
        before = {thread.ident for thread in threading.enumerate()}
        threading.Event().wait(0.04)
        assert {thread.ident for thread in threading.enumerate()} - before == set()  # no new thread; one may end


def test_idle_tracker_keeps_explicit_hold_and_closes_auto_hold() -> None:
    from sharpit.fastapi.install import IdleTracker

    now = [0.0]
    held = [False]
    events: list[str] = []

    class Hooks:
        def suspend(self) -> None:
            events.append("suspend")
            held[0] = True  # deterministic enable interleaving after check's held() read

        def discard(self) -> None:
            events.append("discard")

        def resume(self) -> None:
            events.append("resume")

    tracker = IdleTracker(Hooks(), 5.0, lambda: held[0], lambda: now[0])
    now[0] = 6.0
    tracker.check()
    tracker.mark_active()
    assert events == ["suspend", "discard"]
    tracker.close()
    assert tracker.auto_suspended is False


def test_low_footprint_routes_work_with_cli_disabled() -> None:
    with _client(cli_enabled=False) as client:
        assert client.get("/sharpit/api/live-memory/footprint").status_code == 200
        enabled = client.post("/sharpit/api/live-memory/footprint", json={"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["active"] is True


def _toggle_status(body: bytes) -> int:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    csrf = client.get("/sharpit/api/live-memory/footprint").cookies.get("sharpit-csrf")
    headers = {"content-type": "application/json", **({"X-Sharpit-CSRF": csrf} if csrf else {})}
    return client.post("/sharpit/api/live-memory/footprint", content=body, headers=headers).status_code


def test_an_oversized_toggle_body_is_refused_before_parsing() -> None:
    assert _toggle_status(b'{"enabled": true, "pad": "' + b"x" * 5_000 + b'"}') == 413


def test_a_toggle_body_nested_past_the_parser_limit_is_refused_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_SMALL_BODY_CAP", 1_000_000)
    assert _toggle_status(b"[" * 200_000) == 400
