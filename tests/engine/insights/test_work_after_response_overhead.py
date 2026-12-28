"""The ``work-after-response`` check reads a request with many transactions in linear time."""

from __future__ import annotations

import time

from tests.overhead import check_wall_budget

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.collectors.insights.kinds.work_after_response import evaluate
from sharpit.engine.collectors.insights.snapshot import Snapshot

MS = 1_000_000


def _seconds(transactions: int) -> float:
    info = RequestInfo(
        "bulk", "ctx", "GET", "/bulk", None, 0, 30 * MS, response_ended_ns=30 * MS, call_ended_ns=31 * MS
    )
    own = {"requestId": "bulk", "thread": "worker-1"}
    begins = [(100 + 10 * i) * MS for i in range(transactions)]
    insert = "INSERT INTO items VALUES (?)"
    records: dict[str, tuple[dict[str, object], ...]] = {
        "http": (http_event(info, [], MS, 200, "/bulk"),),
        "transaction": tuple({**own, "startNanos": at, "durationNanos": 5 * MS} for at in begins),
        "sql": tuple(
            {**own, "sql": insert, "provenance": "EXECUTION", "completedNanos": at + 2 * MS, "durationNanos": MS}
            for at in begins
        ),
    }
    times: list[float] = []
    for _ in range(3):
        snapshot = Snapshot({}, records)  # a fresh request index
        started = time.perf_counter()
        evaluation = evaluate(snapshot)
        times.append(time.perf_counter() - started)
        assert f"{transactions} commits" in evaluation.findings[0].sentence
    return min(times)


def test_evaluation_time_grows_linearly_with_the_transactions_of_a_request() -> None:
    small = _seconds(400)
    # 8 times the transactions: 8 times the time if linear, 64 if quadratic
    check_wall_budget("work after the response, 3,200 transactions", _seconds(3_200), 24 * small)
