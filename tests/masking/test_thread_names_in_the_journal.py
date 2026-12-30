"""The journal's masked thread names: hidden as an event's other texts are, and apart where their readers join by
thread."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.masking import Exposure, Masker

KEY = "sk_" + "live_" + "a1B2" * 6


def _names(exposure: Exposure, *events: dict[str, Any]) -> list[tuple[object, object]]:
    journal = RuntimeJournal(masker=Masker(exposure, True))
    for event in events:
        journal.offer(event)
    records = journal.view(("sql", "transaction"))[1]
    return [(event["thread"], event.get("endThread")) for rows in records.values() for event in rows]


def _transaction(thread: str, end_thread: str | None = None) -> dict[str, Any]:
    return {"source": "transaction", "thread": thread, "endThread": end_thread}


def test_a_view_numbers_masked_threads_in_the_order_they_are_seen() -> None:
    first, second = f"worker {KEY}z", f"worker {KEY}a"
    assert _names(
        Exposure.MASKED, _transaction(first, second), _transaction(second, first), _transaction("w", "w")
    ) == [("****** #1", "****** #2"), ("****** #2", "****** #1"), ("w", "w")]


def test_a_thread_has_one_number_in_every_source_of_a_view() -> None:
    names = _names(Exposure.MASKED, _transaction(f"b {KEY}"), {"source": "sql", "thread": f"b {KEY}"})
    assert {name for name, _ in names} == {"****** #1"}


@pytest.mark.parametrize(("exposure", "shown"), [(Exposure.METADATA_ONLY, None), (Exposure.FULL, f"b {KEY}")])
def test_a_name_that_is_withheld_or_shown_gets_no_number(exposure: Exposure, shown: str | None) -> None:
    assert _names(exposure, _transaction(f"b {KEY}")) == [(shown, None)]
