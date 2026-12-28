"""Where a statement lies among the transactions of its request: the same answer as a scan of all of them, with work
that follows the events and not the transactions times the statements."""

from __future__ import annotations

import random
from typing import Any

import pytest
from tests.work import lines_executed

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.kinds import (
    errors_behind_2xx,
    repeated_selects,
    split_transaction_writes,
    unbatched_write_loop,
)
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows, Window
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

Row = dict[str, Any]
SELECT = "select * from tags where id = ?"
INSERT = "insert into tags (name) values (?)"


def _tx(start: int, duration: int, **changes: object) -> Row:
    return {
        "source": "transaction", "method": "TagService.save", "thread": "t1", "startNanos": start,
        "durationNanos": duration, "begun": True, "boundaryKnown": True, "savepoint": False, "nested": False,
        "rolledBack": False, "failureClass": None, **changes,
    }  # fmt: skip


def _sql(statement: str, completed: int | None, **changes: object) -> Row:
    event: Row = {
        "source": "sql", "sql": statement, "thread": "t1", "provenance": "EXECUTION", "durationNanos": 1,
        "failed": False, "batchSize": 1, "dataSource": "db", "callSite": "repo.py:1", "sqlEffect": "unknown", **changes,
    }  # fmt: skip
    return event if completed is None else {**event, "completedNanos": completed}


def _journal(*requests: list[Row]) -> RuntimeJournal:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.MASKED, True))
    for number, children in enumerate(requests, start=1):
        for child in children:
            journal.offer({**child, "requestId": f"r{number}", "epochMillis": 1_000 + number})
        info = RequestInfo(f"r{number}", "ctx", "POST", "/tags", "/tags", 0, 10**12)
        journal.offer(http_event(info, [], (1_000 + number) * 1_000_000, 200, "/tags"))
    return journal


def _scanned(windows: TransactionWindows, statement: Row, *, independent_only: bool) -> Window | None:
    """The definition: of all windows in recorded order, the first of the shortest that contain the statement."""
    completed = statement.get("completedNanos")
    if not isinstance(completed, int) or completed < 0:
        return None
    found: Window | None = None
    for window in windows.windows:
        if (
            (not independent_only or window.independent)
            and window.contains(statement, completed)
            and (found is None or window.span() < found.span())
        ):
            found = window
    return found


def _random_request(rng: random.Random) -> tuple[list[Row], list[Row]]:
    """Few distinct times, so that windows often share a start, an end or their length."""
    threads = ["t1", "t1", "t2", None]
    transactions = [
        _tx(
            rng.randrange(-1, 12), rng.randrange(-1, 8), thread=rng.choice(threads), endThread=rng.choice(threads),
            savepoint=rng.random() < 0.3, nested=rng.random() < 0.3, rolledBack=rng.random() < 0.3,
            begun=rng.random() < 0.9, boundaryKnown=rng.random() < 0.8,
        )
        for _ in range(rng.randrange(7))
    ]  # fmt: skip
    statements = [
        _sql(rng.choice([SELECT, INSERT]), rng.choice([None, -1, *range(20)]), thread=rng.choice(threads))
        for _ in range(rng.randrange(12))
    ]
    return transactions, statements


def test_the_innermost_transaction_is_the_one_a_scan_of_all_of_them_finds() -> None:
    rng = random.Random(321)
    placed = ties = 0
    for _ in range(3_000):
        transactions, statements = _random_request(rng)
        windows = TransactionWindows(transactions, statements)
        for statement in [*statements, _sql(SELECT, 5)]:  # the last is none of the request's own
            inner = _scanned(windows, statement, independent_only=False)
            assert windows.innermost(statement) is inner
            assert windows.committing(statement) is _scanned(windows, statement, independent_only=True)
            if inner is not None:
                placed += 1
                at = statement["completedNanos"]
                ties += sum(w.span() == inner.span() and w.contains(statement, at) for w in windows.windows) > 1
    assert placed > 5_000
    assert ties > 300  # which of two equals it is, is part of the answer


def test_a_report_places_the_transactions_of_a_request_once(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = [
        [_tx(100, 50), _tx(200, 50), *(_sql(INSERT, 110 + i) for i in range(10)), _sql(INSERT, 220)] for _ in range(3)
    ]
    service = InsightsService(_journal(*requests))
    built: list[int] = []
    original = TransactionWindows.__init__

    def counting(self: TransactionWindows, *args: Any) -> None:
        built.append(1)
        original(self, *args)

    monkeypatch.setattr(TransactionWindows, "__init__", counting)
    report: Any = service.report()
    observed = {row["kind"] for row in report["observations"]}

    assert {"split-transaction-writes", "unbatched-write-loop"} <= observed
    assert len(built) == len(requests)


@pytest.mark.parametrize(
    ("kind", "statement", "rolled_back"),
    [
        (repeated_selects, SELECT, False),
        (split_transaction_writes, INSERT, False),
        (unbatched_write_loop, INSERT, False),
        (errors_behind_2xx, INSERT, True),
    ],
)
def test_the_work_of_a_kind_follows_the_events_of_a_request(kind: Any, statement: str, rolled_back: bool) -> None:
    many = 1_000
    transactions = [_tx(100 * i, 50, rolledBack=rolled_back) for i in range(1, many + 1)]
    snapshot = project(_journal([*transactions, *(_sql(statement, 100 * i + 20) for i in range(1, many + 1))]))
    limit = 1_500 * many  # 143 to 1,113 for each, at 250 as at 1,000; one pass more for each is 4,000 or more

    lines = lines_executed(lambda: kind.evaluate(snapshot), limit)

    assert lines <= limit, f"more than {limit} lines for {many} transactions and as many statements"
