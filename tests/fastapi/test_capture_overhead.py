"""Per-request capture overhead (spec §4, §14.1): rounds of 1 000 requests to a bare route, capture on (every panel
enabled) against the same install with the four capture panels disabled (no middleware). The two sides alternate
(`tests/overhead.py`), so a busy machine slows both alike. How to read a failure: docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

from starlette.authentication import SimpleUser
from starlette.responses import PlainTextResponse
from starlette.types import Message
from tests.overhead import check_budget, paired

from fastapi import Depends, FastAPI
from sharpit import install
from sharpit.fastapi.adapter import SharpitHandle

BUDGET_MS = 0.2
ROUNDS, REQUESTS = 10, 1000
CAPTURE_PANELS = ("http-exchanges", "exceptions", "sql-trace", "activity", "security-logs")
SCOPE = {
    "type": "http",
    "asgi": {"version": "3.0"},
    "http_version": "1.1",
    "method": "GET",
    "scheme": "http",
    "path": "/bare",
    "raw_path": b"/bare",
    "root_path": "",
    "query_string": b"",
    "headers": [(b"host", b"localhost"), (b"user-agent", b"bench"), (b"accept", b"*/*")],
    "client": ("127.0.0.1", 50000),
    "server": ("localhost", 80),
    "user": SimpleUser("bench"),  # the principal read runs on the measured path
}


async def _session() -> AsyncIterator[None]:
    yield  # its exit runs after the response, where the capture marks it


def _app(capture: bool) -> tuple[FastAPI, SharpitHandle]:
    app = FastAPI()

    @app.get("/bare", dependencies=[Depends(_session)])
    async def bare() -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        return PlainTextResponse("ok")

    panels = {} if capture else {p: {"enabled": False} for p in CAPTURE_PANELS}
    return app, install(app, enabled="ON", show_banner=False, panels=panels)


async def _receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: Message) -> None:
    return None


async def _round_ns(app: FastAPI) -> float:
    started = time.perf_counter_ns()
    for _ in range(REQUESTS):
        await app(dict(SCOPE), _receive, _send)
    return (time.perf_counter_ns() - started) / REQUESTS


def test_request_overhead_budget():
    (off_app, _), (on_app, on_handle) = _app(False), _app(True)
    loop = asyncio.new_event_loop()
    try:
        for app in (off_app, on_app):
            loop.run_until_complete(app(dict(SCOPE), _receive, _send))  # builds the middleware stack outside the timing
        result = paired(
            lambda: loop.run_until_complete(_round_ns(off_app)),
            lambda: loop.run_until_complete(_round_ns(on_app)),
            ROUNDS,
        )
    finally:
        loop.close()
    exchanges = on_handle.context.capture.exchanges
    assert exchanges is not None
    report = exchanges.report(None, None, None, None, None)
    assert report["total"] > 0, "capture never ran: the number means nothing"
    journal = on_handle.context.capture.journal
    assert journal is not None
    assert journal.sampler is None, "this budget is for a request that is recorded in full"
    assert any(
        header["name"].lower() == "x-sharpit-request-id"
        for row in report["exchanges"]
        for header in row["responseHeaders"]
    ), "the measured capture path did not emit the request id header"
    check_budget("capture per request", result, BUDGET_MS * 1e6, "ms", 1e6)


def test_suspended_request_overhead_budget():
    """Plan scenario 2: with the capture-middleware hook suspended (low-footprint), the pass-through stays in budget."""
    (off_app, _), (on_app, on_handle) = _app(False), _app(True)
    hook = next(h for h in on_handle.context.capture.hooks.hooks() if h.name == "capture-middleware")
    loop = asyncio.new_event_loop()
    try:
        for app in (off_app, on_app):
            loop.run_until_complete(app(dict(SCOPE), _receive, _send))  # builds the middleware stack outside the timing
        exchanges = on_handle.context.capture.exchanges
        assert exchanges is not None
        recorded = exchanges.report(None, None, None, None, None)["total"]
        hook.suspend()
        result = paired(
            lambda: loop.run_until_complete(_round_ns(off_app)),
            lambda: loop.run_until_complete(_round_ns(on_app)),
            ROUNDS,
        )
    finally:
        loop.close()
    assert exchanges.report(None, None, None, None, None)["total"] == recorded, "the suspended path recorded"
    check_budget("capture per request, suspended", result, BUDGET_MS * 1e6, "ms", 1e6)
