"""``POST /activity/journal/clear``: confirmation, panel gates, what it empties, and the loss horizon it leaves."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.insights.requests import RequestIndex
from sharpit.engine.guard import PANEL_ACCESS_DENIED
from sharpit.fastapi.adapter import SharpitHandle

API = "/sharpit/api"
CLEAR = f"{API}/activity/journal/clear"
CONFIRMATION_REQUIRED = (
    "Clear recording requires confirm=true because it drops every recorded event and aggregate of this run, and the "
    "sharpit agent's evidence recorded with them."
)
HANDLES: list[SharpitHandle] = []


@pytest.fixture(autouse=True)
def _uninstall(recorded_audit_hook: list[Any]) -> Iterator[None]:
    del recorded_audit_hook  # the files sensor below never arms the real audit hook
    yield
    while HANDLES:
        HANDLES.pop().uninstall_capture()


def _recorded(**options: Any) -> tuple[TestClient, SharpitHandle]:
    """An application with one recorded request, its HTTP exchange and one side-effect row."""
    app = FastAPI()

    @app.get("/pets")
    def pets() -> list[str]:  # pyright: ignore[reportUnusedFunction]
        return ["rex"]

    settings = {"enabled": "ON", "show_banner": False, "config_scan": False, "agent_sensors": ("files",)}
    handle = install(app, **{**settings, **options})
    HANDLES.append(handle)
    client = _client(app)
    client.get("/pets")
    handle.context.capture.sensors.rows.append(
        {"source": "files", "kind": "write", "target": "./report.csv", "at": time.time_ns() // 1_000_000, "count": 1}
    )
    return client, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


def _retained(handle: SharpitHandle) -> dict[str, int]:
    capture = handle.context.capture
    return {
        "journal": capture.journal.status()["retainedEvents"],
        "exchanges": len(capture.exchanges.rows()),
        "side-effects": capture.side_effects.sensor("files", 0, 20)["page"]["total"],
    }


RECORDED = {"journal": 1, "exchanges": 1, "side-effects": 1}


def test_a_confirmed_clear_answers_the_events_it_dropped() -> None:
    # ported: RuntimeJournalServiceTests.clearingNeedsConfirmationThenDropsTheEventsAndAggregatesButKeepsTheCounts
    client, _handle = _recorded()
    response = client.post(CLEAR, json={"confirm": True})
    assert (response.status_code, response.json()) == (
        200,
        {
            "status": "cleared",
            "message": "Cleared 1 recorded event and the aggregates of this run.",
            "clearedEvents": 1,
        },
    )


def test_a_second_clear_counts_no_event() -> None:
    client, _handle = _recorded()
    client.post(CLEAR, json={"confirm": True})
    response = client.post(CLEAR, json={"confirm": True})
    assert response.json() == {
        "status": "cleared",
        "message": "Cleared 0 recorded events and the aggregates of this run.",
        "clearedEvents": 0,
    }


@pytest.mark.parametrize("store", list(RECORDED))
def test_a_confirmed_clear_empties_each_store(store: str) -> None:
    client, handle = _recorded()
    assert _retained(handle)[store] == 1
    client.post(CLEAR, json={"confirm": True})
    assert _retained(handle)[store] == 0


def test_a_clear_keeps_the_counts_since_startup() -> None:
    # ported: RuntimeJournalServiceTests.clearingNeedsConfirmationThenDropsTheEventsAndAggregatesButKeepsTheCounts
    client, _handle = _recorded()
    cleared = client.post(CLEAR, json={"confirm": True}).status_code
    status = client.get(f"{API}/activity/journal").json()
    assert (cleared, status["recorded"], status["evictedEvents"]) == (200, {"http": 1}, 0)


@pytest.mark.parametrize(
    "body",
    [b"", b"null", b"{}", b'{"confirm": null}', b'{"confirm": false}', b'{"confirm": "true"}', b'{"confirm": 1}', b"["],
)
def test_a_clear_without_confirmation_changes_nothing(body: bytes) -> None:
    # ported: AbstractBootUiApiConformanceTest.runtimeJournalReportsOneShapeAndClearingItNeedsConfirmation
    client, handle = _recorded()
    response = client.post(CLEAR, content=body, headers={"content-type": "application/json"})
    assert (response.status_code, response.json()) == (
        400,
        {"status": "blocked", "message": CONFIRMATION_REQUIRED, "clearedEvents": 0},
    )
    assert _retained(handle) == RECORDED


def test_an_oversized_body_is_refused_and_changes_nothing() -> None:
    client, handle = _recorded(mcp_max_payload_bytes=1024)
    response = client.post(CLEAR, json={"confirm": True, "padding": "x" * 2048})
    assert (response.status_code, response.json()) == (413, {"error": "Request payload exceeds limit"})
    assert _retained(handle) == RECORDED


@pytest.mark.parametrize("body", [{"confirm": True}, {}])
def test_a_disabled_journal_is_unavailable_whatever_the_confirmation(body: dict[str, Any]) -> None:
    # ported: RuntimeJournalServiceTests.aMissingOrDisabledJournalReportsItselfDisabledAndCannotBeCleared
    app = FastAPI()
    HANDLES.append(install(app, enabled="ON", show_banner=False, config_scan=False, runtime_journal_enabled=False))
    response = _client(app).post(CLEAR, json=body)
    assert (response.status_code, response.json()) == (
        404,
        {
            "status": "unavailable",
            "message": "The runtime journal is disabled (SHARPIT_RUNTIME_JOURNAL_ENABLED=false).",
            "clearedEvents": 0,
        },
    )


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"read_only": True}, "sharpit is read-only via SHARPIT_READ_ONLY=true"),
        (
            {"panels": {"activity": {"read_only": True}}},
            "Panel is read-only via SHARPIT_PANELS_ACTIVITY_READ_ONLY=true",
        ),
    ],
    ids=["global", "panel"],
)
def test_a_read_only_panel_refuses_the_clear(options: dict[str, Any], reason: str) -> None:
    client, handle = _recorded(**options)
    response = client.post(CLEAR, json={"confirm": True})
    assert (response.status_code, response.json()) == (
        403,
        {"error": PANEL_ACCESS_DENIED, "panel": "activity", "reason": reason},
    )
    assert _retained(handle) == RECORDED


def test_a_disabled_panel_refuses_the_clear_an_enabled_one_accepts() -> None:
    enabled, _handle = _recorded()
    assert enabled.post(CLEAR, json={"confirm": True}).status_code == 200
    client, handle = _recorded(panels={"activity": {"enabled": False}})
    response = client.post(CLEAR, json={"confirm": True})
    assert (response.status_code, response.json()["error"]) == (403, PANEL_ACCESS_DENIED)
    assert _retained(handle)["exchanges"] == 1
    assert _retained(handle)["side-effects"] == 1


def test_a_request_running_during_the_clear_is_left_out_of_the_insights() -> None:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    HANDLES.append(handle)
    journal = handle.context.capture.journal

    @app.get("/slow")
    def slow() -> str:  # pyright: ignore[reportUnusedFunction]
        journal.offer({"source": "sql", "epochMillis": time.time_ns() // 1_000_000, "requestId": "running"})
        _client(app).post(CLEAR, json={"confirm": True})
        return "done"

    _client(app).get("/slow")
    _status, records, _newest, horizon = journal.view(("http", "sql"))
    assert records["sql"] == ()
    assert RequestIndex(records["http"], horizon).left_out == 1
