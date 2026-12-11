"""The Live Activity read under concurrent producers, evictions and clears (scenario S23)."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from typing import NamedTuple

from sharpit.engine.capture.activity_feed import render_feed
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings import load_settings

SETTINGS = load_settings({}, {})
SOURCES = frozenset({"http", "sql", "log"})
PRODUCERS = 4
OFFERS = 1_500  # per producer
READS = 150
CLEARS = 40


def _event(producer: int, n: int) -> dict[str, object]:
    request_id = f"p{producer}-{n}"  # an http row's id is its request id: unique, so a repeated id is a fault
    shared = {"thread": f"worker-{producer}", "requestId": request_id, "epochMillis": 1_700_000_000_000 + n}
    match n % 3:
        case 0:
            return {
                "source": "http",
                "method": "GET",
                "path": f"/o/{n}",
                "status": 200,
                "durationNanos": 1_000,
                **shared,
            }
        case 1:
            return {"source": "sql", "sql": f"select a from owner where id = {n}", "durationNanos": 500_000, **shared}
        case _:
            return {"source": "log", "level": "ERROR", "logger": "app", "template": f"failed {n}", **shared}


class _Read(NamedTuple):
    sequences: tuple[int, ...]  # of the raw window, newest first
    ids: list[str]  # of the rendered rows


def _run_together(works: list[Callable[[], None]]) -> list[BaseException]:
    """Run every work on its own thread, switching often, and return what escaped them."""
    errors: list[BaseException] = []

    def guarded(work: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            try:
                work()
            except BaseException as error:  # noqa: BLE001 - collected and asserted by the test
                errors.append(error)

        return run

    threads = [threading.Thread(target=guarded(work)) for work in works]
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads often, so a read that skips the lock meets an append mid-walk
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    return errors


def test_characterization_concurrent_feed_reads_offers_evictions_and_clears_never_raise_or_repeat_an_id() -> None:
    # no BootUI test; covers JournalActivityFeed.java:191-318 read under the journal's lock while producers append
    journal = RuntimeJournal(
        masker=Masker(Exposure.MASKED, True, token="threads-test-token"), run_id="run-t", max_events=64
    )
    reads: list[_Read] = []

    def produce(producer: int) -> Callable[[], None]:
        def work() -> None:
            for n in range(OFFERS):
                journal.offer(_event(producer, n))

        return work

    def read() -> None:
        for _ in range(READS):
            window = journal.feed_window(SOURCES, 64)
            feed = render_feed(journal, SETTINGS)
            assert feed is not None
            reads.append(_Read(tuple(event.sequence for event in window.events), [row["id"] for row in feed.entries]))

    def clear() -> None:
        for _ in range(CLEARS):
            journal.discard()

    errors = _run_together([*(produce(p) for p in range(PRODUCERS)), read, clear])

    assert [repr(error) for error in errors] == []
    assert max((len(r.ids) for r in reads), default=0) > 0, "positive control: no read held rows"
    assert [r.ids for r in reads if len(set(r.ids)) != len(r.ids)] == [], "an id repeated inside one response"
    assert [r.sequences for r in reads if list(r.sequences) != sorted(set(r.sequences), reverse=True)] == []
    newest = [r.sequences[0] for r in reads if r.sequences]
    assert newest == sorted(newest), "the newest sequence of a later read is never below an earlier one"
