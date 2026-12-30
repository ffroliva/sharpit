"""Shared reader for the log-tail SSE stream (``GET /sharpit/api/log-tail/stream``)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
from fastapi.testclient import TestClient

LOG_STREAM_PATH = "/sharpit/api/log-tail/stream"
LogEvent = dict[str, Any]


def read_log_stream(
    client: TestClient,
    path: str = LOG_STREAM_PATH,
    *,
    ready: Callable[[list[LogEvent]], bool] | None = None,
    attempts: int = 50,
) -> tuple[httpx.Response, list[LogEvent]]:
    """Reconnect as a browser does until the log stream delivers events matching ``ready`` (or any event)."""
    for _ in range(attempts):  # a stalled runner can use up a stream's 50 ms before its first event
        response = client.get(path)
        events: list[LogEvent] = [
            json.loads(line.removeprefix("data:"))
            for line in response.text.splitlines()
            if line.startswith("data:") and "{" in line
        ]
        if events and (ready is None or ready(events)):
            return response, events
    raise AssertionError("the log stream never sent the logged line")
