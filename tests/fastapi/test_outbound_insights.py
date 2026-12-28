"""The Runtime Insights checks over ``rest-client`` events that the wrap published, not over events a test wrote."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.collectors.insights.service import insights_service

SLOW_REQUEST, SLOW_SECONDS = 6, 0.15


@pytest.fixture(scope="module")
def found() -> Iterator[dict[str, tuple[dict[str, Any], list[list[str]]]]]:
    """By kind: the observation of a route that answers 200 while its provider answers 503, and once late."""
    app = FastAPI()
    calls = iter(range(SLOW_REQUEST + 1))

    def provider(_request: httpx.Request) -> httpx.Response:
        if next(calls) == SLOW_REQUEST:
            time.sleep(SLOW_SECONDS)
        return httpx.Response(503)

    @app.get("/quote")
    def quote() -> dict[str, bool]:
        with httpx.Client(transport=httpx.MockTransport(provider)) as client:
            client.get("https://api.example.test/quote")
        return {"ok": True}

    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app) as client:
        for _ in range(SLOW_REQUEST + 1):
            client.get("/quote")
        service = insights_service(handle.context)
        yield {
            str(row["kind"]): (row, [r["cells"] for r in service.insight(str(row["id"]))["rows"]])
            for row in service.report()["observations"]
        }
    handle.uninstall_capture()


def test_a_failed_call_behind_a_200_names_the_answer_and_the_host(found: Any) -> None:
    assert "503 GET api.example.test" in str(found.get("errors-behind-2xx"))


def test_the_time_of_a_late_answer_explains_the_outlier(found: Any) -> None:
    rows = [cells for cells in found.get("route-latency-outliers", (None, []))[1] if cells[0] == "REST client calls"]
    assert len(rows) == 1


def test_the_time_breakdown_says_it_does_not_place_the_calls(found: Any) -> None:
    limitations = " ".join(found["route-time-breakdown"][0]["limitations"])
    assert "made outbound HTTP calls, which this check does not place" in limitations
