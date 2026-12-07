"""The journal's bounded, newest-first read for Live Activity (scenarios S9, S19, S20).

no BootUI test; covers RuntimeJournal.java:754-755 (row ids ``<runId>-<seq>``: the sequence is stable per event).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from sharpit.engine.capture.journal import SCALAR_BYTES, RuntimeJournal
from sharpit.engine.masking import Exposure, Masker

TOKEN = "sharpit-test-token-" + "77d0e1"


def _offer_all(journal: RuntimeJournal, *events: dict[str, object]) -> None:
    for event in events:
        assert journal.offer(event)


def _sequences(journal: RuntimeJournal, sources: frozenset[str] = frozenset({"http"}), limit: int = 100) -> list[int]:
    return [fed.sequence for fed in journal.feed_window(sources, limit).events]


def test_the_window_returns_the_newest_events_first_up_to_the_bound() -> None:
    journal = RuntimeJournal()
    _offer_all(journal, *({"source": "http", "n": n} for n in range(5)))
    window = journal.feed_window(frozenset({"http"}), 3)
    assert [fed.event["n"] for fed in window.events] == [4, 3, 2]
    assert [fed.sequence for fed in window.events] == [4, 3, 2]
    assert all(type(fed.stamp) is int and fed.stamp > 0 for fed in window.events)


def test_the_window_keeps_only_the_requested_sources_and_counts_what_it_examined() -> None:
    journal = RuntimeJournal()
    _offer_all(journal, *({"source": source, "n": n} for n in range(4) for source in ("http", "sql", "log")))
    window = journal.feed_window(frozenset({"sql"}), 4)
    assert [(fed.event["source"], fed.event["n"]) for fed in window.events] == [("sql", 3)]
    assert window.examined == 4
    whole = journal.feed_window(frozenset({"sql", "log"}), 1_000)
    assert len(whole.events) == 8
    assert whole.examined == 12


def test_the_feed_window_examines_no_more_than_its_bound() -> None:
    journal = RuntimeJournal(max_events=500)
    _offer_all(journal, *({"source": "http", "n": n} for n in range(500)))
    unmatched = journal.feed_window(frozenset({"sql"}), 10)
    assert unmatched.events == ()
    assert unmatched.examined == 10
    assert unmatched.retained == 500


@pytest.mark.parametrize("limit", [0, -1])
def test_a_zero_or_negative_bound_gives_an_empty_window(limit: int) -> None:
    journal = RuntimeJournal()
    _offer_all(journal, {"source": "http"}, {"source": "http"})
    assert len(journal.feed_window(frozenset({"http"}), 1).events) == 1
    window = journal.feed_window(frozenset({"http"}), limit)
    assert window.events == ()
    assert window.examined == 0


def test_retained_is_the_ring_length() -> None:
    journal = RuntimeJournal(max_events=3)
    _offer_all(journal, *({"source": "http", "n": n} for n in range(5)))
    assert journal.feed_window(frozenset({"http"}), 1).retained == 3


def test_the_sequence_is_stable_while_the_ring_evicts() -> None:
    journal = RuntimeJournal(max_events=3)
    _offer_all(journal, *({"source": "http", "n": n} for n in range(6)))
    window = journal.feed_window(frozenset({"http"}), 10)
    assert [(fed.sequence, fed.event["n"]) for fed in window.events] == [(5, 5), (4, 4), (3, 3)]


def _flat_size(event: dict[str, str | int | bool | None]) -> int:
    return sum(len(k) + (len(v) if isinstance(v, str) else SCALAR_BYTES) for k, v in event.items())


OFFERS: dict[str, Callable[[RuntimeJournal, dict[str, str | int | bool | None]], bool]] = {
    "offer": lambda journal, event: journal.offer(event),
    "offer_flat": lambda journal, event: journal.offer_flat(event),
    "offer_flat_sized": lambda journal, event: journal.offer_flat(event, _flat_size(event), 0),
}


@pytest.mark.parametrize("how", sorted(OFFERS))
def test_the_sequence_is_the_same_through_offer_and_offer_flat(how: str) -> None:
    journal = RuntimeJournal(max_events=2)
    for n in range(3):
        assert OFFERS[how](journal, {"source": "http", "n": n})
    assert _sequences(journal) == [2, 1]


def test_the_sequence_is_not_reused_after_discard() -> None:
    journal = RuntimeJournal()
    _offer_all(journal, {"source": "http", "n": 0}, {"source": "http", "n": 1})
    assert _sequences(journal) == [1, 0]
    journal.discard()
    _offer_all(journal, {"source": "http", "n": 2})
    assert _sequences(journal) == [2]


def test_a_feed_read_leaves_the_journal_counters_and_ring_unchanged() -> None:
    journal = RuntimeJournal(max_events=3)
    _offer_all(journal, *({"source": source, "n": n} for n in range(3) for source in ("http", "sql")))
    journal.discard()
    _offer_all(journal, {"source": "http", "n": 9}, {"source": "log", "n": 9})
    before = (journal.status(), journal._clears, list(journal._events))  # pyright: ignore[reportPrivateUsage]
    window = journal.feed_window(frozenset({"http", "log"}), 10)
    after = (journal.status(), journal._clears, list(journal._events))  # pyright: ignore[reportPrivateUsage]
    assert len(window.events) == 2
    assert after == before


def _secret_events() -> list[dict[str, object]]:
    return [
        {"source": "http", "path": "/a;jsessionid=abc123/b", "requestId": TOKEN, "status": 200},
        {"source": "http", "message": "login password=hunter2", "thread": "worker-1", "durationNanos": 5},
    ]


def test_masked_events_equal_records_for_the_same_events() -> None:
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True, token=TOKEN))
    events = _secret_events()
    _offer_all(journal, *events)
    shown = journal.records("http")
    assert len(shown) == 2
    assert journal.masked_events("http", events) == shown


def test_masked_events_accept_a_reduced_event_holding_only_one_field() -> None:
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True, token=TOKEN))
    statement = "select * from owner where password = 'hunter2'"
    _offer_all(journal, {"source": "sql", "sql": statement, "durationNanos": 1})
    (recorded,) = journal.records("sql")
    memo: dict[tuple[str, str | None], object] = {}
    assert journal.masked_events("sql", [{"sql": statement}], memo=memo) == ({"sql": recorded["sql"]},)
    assert memo, "the reduced event was masked through the shared memo"


# Task 4 removes these marks; applied after the definitions so each test's source is unchanged when they go
_TASK_4 = pytest.mark.xfail(strict=True, reason="Task 4")
test_the_window_returns_the_newest_events_first_up_to_the_bound = _TASK_4(
    test_the_window_returns_the_newest_events_first_up_to_the_bound
)
test_the_window_keeps_only_the_requested_sources_and_counts_what_it_examined = _TASK_4(
    test_the_window_keeps_only_the_requested_sources_and_counts_what_it_examined
)
test_the_feed_window_examines_no_more_than_its_bound = _TASK_4(test_the_feed_window_examines_no_more_than_its_bound)
test_a_zero_or_negative_bound_gives_an_empty_window = _TASK_4(test_a_zero_or_negative_bound_gives_an_empty_window)
test_retained_is_the_ring_length = _TASK_4(test_retained_is_the_ring_length)
test_the_sequence_is_stable_while_the_ring_evicts = _TASK_4(test_the_sequence_is_stable_while_the_ring_evicts)
test_the_sequence_is_the_same_through_offer_and_offer_flat = _TASK_4(
    test_the_sequence_is_the_same_through_offer_and_offer_flat
)
test_the_sequence_is_not_reused_after_discard = _TASK_4(test_the_sequence_is_not_reused_after_discard)
test_a_feed_read_leaves_the_journal_counters_and_ring_unchanged = _TASK_4(
    test_a_feed_read_leaves_the_journal_counters_and_ring_unchanged
)
test_masked_events_equal_records_for_the_same_events = _TASK_4(test_masked_events_equal_records_for_the_same_events)
test_masked_events_accept_a_reduced_event_holding_only_one_field = _TASK_4(
    test_masked_events_accept_a_reduced_event_holding_only_one_field
)
