"""The pool sizing report of a large recording stays within the read budget of the runtime insights."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest
from tests.engine.insights.test_insights_pool_demand import QUIET, connection, spent
from tests.engine.insights.test_pool_sizing import Sizing
from tests.overhead import check_wall_budget

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.masking import Exposure, Masker


@pytest.mark.parametrize(
    ("pools", "requests", "checkouts"), [(1, 1, 4_000), (100, 250, 1)], ids=["one-request", "hundred-pools"]
)
def test_the_pool_sizing_report_stays_within_the_read_budget(pools: int, requests: int, checkouts: int):
    """4,000 checkouts of one request, and a full journal of 25,000 checkouts, with their SQL, of 100 pools."""
    names = [f"db{n}" for n in range(pools)]
    run = Sizing(*(replace(QUIET, data_source=name, maximum=20, number=n) for n, name in enumerate(names)))
    run.journal = RuntimeJournal(max_events=60_000, max_bytes=1 << 30, masker=Masker(Exposure.MASKED, True))
    at = 0
    for _ in range(requests):
        events = []
        for number, name in enumerate(names):
            for _ in range(checkouts):
                events += [{**connection(at, 5, name=name), "poolNumber": number}, spent("sql", at + 1, 2)]
                at += 10
        run.request("GET /a", *events)
    service, best = run.service(), float("inf")
    for _ in range(3):
        start = time.perf_counter()
        report = service.pool_sizing()
        best = min(best, time.perf_counter() - start)
    observed = report["pools"][-1]["observed"]
    assert (observed["completedCheckouts"], observed["nonSqlHoldPercent"]) == (requests * checkouts, 60)
    check_wall_budget(f"pool sizing report, {pools} pools", best, 2.0)
