"""Garbage-collection pauses in a running application: the requests they overlapped, and when the callback is there."""

from __future__ import annotations

import gc
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.sensors import gc_pauses
from sharpit.fastapi.capture import CAPTURE_PANELS, wiring_of


@pytest.fixture(autouse=True)
def _no_real_collection(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Only the pauses a test makes, and only the callback a test installs."""
    enabled = gc.isenabled()
    gc.disable()
    others = gc_pauses.installed()
    if others:
        gc.callbacks.remove(gc_pauses._on_collection)
    monkeypatch.setattr(gc_pauses, "_armed", set())
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", 1_000_000)  # as shipped; conftest.py puts it out of reach
    yield
    if others:
        gc.callbacks.append(gc_pauses._on_collection)
    if enabled:
        gc.enable()


@pytest.fixture
def world() -> Iterator[Callable[..., tuple[TestClient, Any]]]:
    handles: list[Any] = []

    def _world(**options: Any) -> tuple[TestClient, Any]:
        app = FastAPI()

        @app.get("/pause")
        def pause() -> None:  # pyright: ignore[reportUnusedFunction]
            gc_pauses._on_collection("start", {"generation": 2})
            time.sleep(0.003)
            gc_pauses._on_collection("stop", {"generation": 2})

        @app.get("/quick")
        def quick() -> None:  # pyright: ignore[reportUnusedFunction]
            return None

        handles.append(install(app, enabled="ON", show_banner=False, config_scan=False, **options))
        return TestClient(app), handles[-1]

    yield _world
    for handle in handles:
        handle.uninstall_capture()


def _http(handle: Any) -> list[dict[str, Any]]:
    return [dict(event) for event in handle.context.capture.journal.records("http")]


def test_a_request_is_charged_with_the_pause_it_ran_through(world: Callable[..., tuple[TestClient, Any]]) -> None:
    client, handle = world()
    client.get("/pause")
    client.get("/quick")
    slow, quick = _http(handle)
    assert slow.get("gcPauses") == 1
    assert 1_000_000 <= slow["gcPauseNanos"] <= slow["durationNanos"]
    assert slow["gcOldestGeneration"] == 2
    assert quick.get("gcPauses") == 0
    assert "gcPauseNanos" not in quick


def test_a_pause_outside_a_request_reaches_the_journal_with_the_next_one(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    client, handle = world()
    client.get("/quick")
    gc_pauses._on_collection("start", {"generation": 1})
    time.sleep(0.003)
    gc_pauses._on_collection("stop", {"generation": 1})
    journal = handle.context.capture.journal
    assert journal.records("gc") == ()
    client.get("/quick")
    assert [event["generation"] for event in journal.records("gc")] == [1]
    assert [event.get("gcPauses") for event in _http(handle)] == [0, 0]


def test_the_callback_is_there_while_a_capturing_application_is(world: Callable[..., tuple[TestClient, Any]]) -> None:
    _, first = world()
    _, second = world()
    assert gc.callbacks.count(gc_pauses._on_collection) == 1
    first.uninstall_capture()
    assert gc_pauses.installed()
    second.uninstall_capture()
    assert not gc_pauses.installed()


def test_suspended_recording_removes_the_callback_and_resuming_brings_it_back(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    client, handle = world()
    assert gc_pauses.installed()
    handle.context.capture.hooks.suspend()
    assert not gc_pauses.installed()
    handle.context.capture.hooks.resume()
    assert gc_pauses.installed()
    client.get("/pause")
    assert _http(handle)[-1].get("gcPauses") == 1


def test_only_the_hook_of_the_pauses_can_be_suspended(world: Callable[..., tuple[TestClient, Any]]) -> None:
    client, handle = world()
    wiring = wiring_of(handle.context)
    assert wiring is not None
    wiring.suspend_hook("gc-pauses")
    client.get("/pause")
    [event] = _http(handle)
    assert not gc_pauses.installed()
    assert "gcPauses" not in event


@pytest.mark.parametrize("sources", [["http"], ["gc"]])
def test_no_callback_without_both_sources(world: Callable[..., tuple[TestClient, Any]], sources: list[str]) -> None:
    _, handle = world(runtime_journal_sources=sources)
    assert handle.context.capture.journal is not None
    assert not gc_pauses.installed()


def test_no_callback_while_every_capture_panel_is_off(world: Callable[..., tuple[TestClient, Any]]) -> None:
    before = list(gc.callbacks)
    client, handle = world(panels=dict.fromkeys(CAPTURE_PANELS, {"enabled": False}))
    assert gc.callbacks == before
    client.get("/quick")
    assert _http(handle) == []
    with client:  # a startup attaches what the installation could not
        client.get("/quick")
        assert gc.callbacks == before


def test_no_callback_after_an_installation_that_came_too_late() -> None:
    before = list(gc.callbacks)
    app = FastAPI()
    client = TestClient(app)
    client.get("/")  # builds the middleware stack
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    try:
        wiring = wiring_of(handle.context)
        assert wiring is not None
        assert wiring.capture_too_late
        assert gc.callbacks == before
        with client:
            client.get("/")
            assert gc.callbacks == before
    finally:
        handle.uninstall_capture()


def test_the_callback_is_there_while_the_insights_panel_is_off(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    client, handle = world(panels={"runtime-insights": {"enabled": False}})
    local = TestClient(client.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    assert local.get("/sharpit/api/runtime-insights").status_code == 403
    assert gc_pauses.installed()
    client.get("/pause")
    assert _http(handle)[0].get("gcPauses") == 1


def test_a_failure_in_the_charge_keeps_the_request(
    world: Callable[..., tuple[TestClient, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, handle = world()

    def _fail(*_: object) -> None:
        raise RuntimeError("planted")

    reached: list[str] = []
    monkeypatch.setattr(gc_pauses.GcPauses, "charge", _fail)
    wiring = wiring_of(handle.context)
    monkeypatch.setattr(wiring, "hook_failed", lambda hook, _exc: reached.append(hook))
    assert client.get("/quick").status_code == 200
    assert reached == ["request end"]
    assert len(_http(handle)) == 1


def test_a_host_that_disabled_its_collector_is_measured_as_without_pauses(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    client, handle = world()
    assert not gc.isenabled()
    client.get("/quick")
    assert _http(handle)[0].get("gcPauses") == 0


def _check(handle: Any) -> dict[str, Any]:
    report: Any = insights_service(handle.context).report()
    return next(check for check in report["checks"] if check["kind"] == "gc-inflated-latency")


def test_a_running_application_evaluates_the_pauses_of_its_requests(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    client, handle = world()
    for path in ("/pause", "/pause", "/pause", "/quick"):
        client.get(path)
    assert _check(handle)["status"] == "EVALUATED"
    report: Any = insights_service(handle.context).report()
    [found] = [row for row in report["observations"] if row["kind"] == "gc-inflated-latency"]
    assert found["status"] == "INSUFFICIENT"
    assert found["sentence"].startswith("A pause completed during 2 of `GET /pause`'s 2 measured requests;")


def test_a_free_threaded_build_is_said_to_be_not_assessed(
    world: Callable[..., tuple[TestClient, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gc_pauses, "free_threaded", lambda: True)
    client, handle = world()
    client.get("/pause")
    check = _check(handle)
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == "Garbage-collection pauses are not assessed on a free-threaded Python build."


def test_a_callback_the_host_removed_is_said_to_measure_nothing(world: Callable[..., tuple[TestClient, Any]]) -> None:
    client, handle = world()
    gc.callbacks.remove(gc_pauses._on_collection)
    client.get("/pause")
    check = _check(handle)
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"].startswith("Garbage-collection pauses are not measured now")


def test_a_journal_without_requests_is_the_reason_rather_than_the_pauses(
    world: Callable[..., tuple[TestClient, Any]],
) -> None:
    _, handle = world(runtime_journal_sources=["gc"])
    assert "the http source" in _check(handle)["reason"]
