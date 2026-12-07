"""S21: the Live Activity read over a full runtime journal, default and text query, against an absolute 50 ms.

The ring holds 50,000 events in the window spike's mix (40 % SQL with a different literal in every statement, 20 % HTTP
on distinct routes, 30 % log, 10 % exception; ``docs/superpowers/spikes/2026-12-07-activity-feed-window.md``) and is
built once per module. Each read is the production ``activity_report`` at the default limit, best of three; no masking
cache survives a read, so every read is as cold as the spike's. How to read a failure:
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from tests.overhead import check_wall_budget

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.activity import activity_report
from sharpit.engine.context import SharpitContext

BUDGET_SECONDS = 0.050  # the plan's ceiling, never raised
RING = 50_000
EPOCH = 1_700_000_000_000


def _block(n: int) -> list[dict[str, object]]:
    """Ten events of two requests: 2 HTTP, 4 SQL, 3 log and 1 exception."""
    events: list[dict[str, object]] = []
    for k in range(2):
        rid = f"req-{n}-{k}"
        at = EPOCH + n * 10 + k
        events.append(
            {
                "source": "http",
                "method": "GET",
                "path": f"/owners/{n}/visits/{k}",
                "routeTemplate": f"/owners{n}/{{id}}/visits",
                "status": 200,
                "durationNanos": 2_000_000,
                "epochMillis": at,
                "requestId": rid,
                "thread": "worker-1",
            }
        )
        events.extend(
            {
                "source": "sql",
                "sql": f"select * from owners where name = 'owner-{n}-{k}-{i}'",
                "durationNanos": 500_000,
                "startedAt": at,
                "requestId": rid,
                "thread": "worker-1",
            }
            for i in range(2)
        )
    at = EPOCH + n * 10 + 5  # a row needs a time to render (activity_rows.readable)
    events.extend(
        {"source": "log", "level": "WARN", "logger": "app", "template": f"slow page {n} {i}", "epochMillis": at}
        for i in range(3)
    )
    events.append({"source": "exception", "exceptionClass": "ValueError", "groupId": f"g{n % 50}", "epochMillis": at})
    return events


@pytest.fixture(scope="module")
def full_ring() -> Iterator[SharpitContext]:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, runtime_journal_max_events=RING)
    try:
        ctx = handle.context
        journal = ctx.capture.journal
        assert journal is not None
        for n in range(RING // 10):
            for event in _block(n):
                journal.offer(event)
        yield ctx
    finally:
        handle.uninstall_capture()


def _best_of_three(ctx: SharpitContext, q: str | None) -> tuple[float, dict[str, Any]]:
    best = float("inf")
    report: dict[str, Any] = {}
    for _ in range(3):
        start = time.perf_counter()
        report = activity_report(ctx, None, None, None, None, q)
        best = min(best, time.perf_counter() - start)
    return best, report


def _assert_full_read(ctx: SharpitContext, report: dict[str, Any], types: set[str]) -> None:
    journal = ctx.capture.journal
    assert journal is not None
    assert journal.status()["retainedEvents"] == RING
    assert report["sources"] == ["Runtime journal"]
    assert {entry["type"] for entry in report["entries"]} == types


def test_live_activity_read_over_a_full_ring_budget(full_ring: SharpitContext) -> None:
    seconds, report = _best_of_three(full_ring, None)
    _assert_full_read(full_ring, report, {"REQUEST", "SQL", "LOG", "EXCEPTION"})
    check_wall_budget("Live Activity default read over a full journal", seconds, BUDGET_SECONDS)


def test_live_activity_text_read_over_a_full_ring_budget(full_ring: SharpitContext) -> None:
    seconds, report = _best_of_three(full_ring, "owners")
    _assert_full_read(full_ring, report, {"REQUEST", "SQL"})  # the rows whose path or statement names owners
    check_wall_budget("Live Activity text read over a full journal", seconds, BUDGET_SECONDS)
