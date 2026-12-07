"""The journal-fed Live Activity feed: exposure gate, selection, panel gate, row ids (scenarios S2, S4, S6, S7, S9,
S11b, S34).

Port of BootUI ``JournalActivityReports.report`` and ``JournalActivityFeed.render`` over the journal's bounded window.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from sharpit.engine.capture import activity_feed
from sharpit.engine.capture.activity_feed import feed_rows, panel_gate
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import exchange_row, http_event
from sharpit.engine.capture.journal import FeedWindow, RuntimeJournal
from sharpit.engine.capture.request_journal import panel_of
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings import SharpitSettings, load_settings

TOKEN = "sharpit-test-token-" + "4f1c9a"  # sharpit's own token: never shown, the canary of these tests
RUN = "run-1"
EPOCH = 1_700_000_000_000
SETTINGS = load_settings({}, {})


def _http(request_id: str | None = "r1", **fields: object) -> dict[str, object]:
    return {
        "source": "http",
        "method": "GET",
        "path": "/owners/7",
        "routeTemplate": "/owners/{id}",
        "status": 200,
        "durationNanos": 2_000_000,
        "epochMillis": EPOCH,
        "thread": "worker-1",
        "requestId": request_id,
        "traceId": None,
        **fields,
    }


def _child(source: str, request_id: str | None = "r1", **fields: object) -> dict[str, object]:
    base: dict[str, dict[str, object]] = {
        "sql": {"sql": "select a from owner where id = ?", "durationNanos": 1_000_000, "startedAt": EPOCH + 1},
        "exception": {"exceptionClass": "ValueError", "groupId": "g1", "durationNanos": -1, "epochMillis": EPOCH + 2},
        "log": {"level": "ERROR", "logger": "app", "template": "failed", "durationNanos": -1, "epochMillis": EPOCH + 3},
        "mail": {"recipients": 1, "attachments": 0, "sent": True, "durationNanos": -1},
        "ai": {"operation": "chat", "model": "m1", "durationNanos": 5_000_000},
    }
    return {"source": source, "thread": "worker-1", "requestId": request_id, **base[source], **fields}


def _journal(exposure: Exposure = Exposure.MASKED, **options: Any) -> RuntimeJournal:
    return RuntimeJournal(masker=Masker(exposure, True, token=TOKEN), run_id=RUN, **options)


class _SpyJournal(RuntimeJournal):
    """A journal that records its feed reads and every event it masks."""

    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        super().__init__(masker=Masker(exposure, True, token=TOKEN), run_id=RUN)
        self.windows: list[FeedWindow] = []
        self.masked: list[tuple[str, tuple[dict[str, object], ...]]] = []

    def feed_window(self, sources: AbstractSet[str], limit: int) -> FeedWindow:
        window = super().feed_window(sources, limit)
        self.windows.append(window)
        return window

    def masked_events(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[tuple[str, str | None], object] | None = None
    ) -> tuple[dict[str, object], ...]:
        held = tuple(events)
        self.masked.append((source, held))
        return super().masked_events(source, held, memo)


def _offer(journal: RuntimeJournal, *events: dict[str, object]) -> None:
    for event in events:
        journal.offer(event)


def _types(rows: list[dict[str, Any]] | None) -> list[str]:
    assert rows is not None
    return [row["type"] for row in rows]


def _family(journal: RuntimeJournal) -> None:
    _offer(journal, *(_child(s) for s in ("sql", "exception", "log", "mail", "ai")), _http())


def test_feed_rows_returns_none_under_metadata_only_without_reading_the_ring() -> None:
    masked = _SpyJournal()
    _family(masked)
    assert feed_rows(masked, SETTINGS)  # positive control: the same fixture under MASKED gives journal rows
    assert masked.windows
    metadata = _SpyJournal(Exposure.METADATA_ONLY)
    _family(metadata)
    assert feed_rows(metadata, SETTINGS) is None
    assert metadata.windows == []
    assert metadata.masked == []


def test_a_request_row_id_is_the_request_id_the_exchange_and_the_journal_share() -> None:
    journal = _journal()
    info = RequestInfo("ab12cd34ef56ab78", "ctx", "GET", "/owners/7", None, 0, 2_000_000)
    event = http_event(info, [], EPOCH * 1_000_000, 200, "/owners/{id}")
    journal.offer(event)
    exchange = exchange_row(
        journal.masker,
        request_id=info.id,
        started_epoch_ns=EPOCH * 1_000_000,
        method="GET",
        path="/owners/7",
        query_string=b"",
        status=200,
        duration_ms=2,
        size=0,
        client=None,
        user=None,
        request_headers=[],
        response_headers=[],
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert [row["type"] for row in rows] == ["REQUEST"]
    assert rows[0]["id"] == exchange["id"]
    assert rows[0]["id"] == event["requestId"]
    assert rows[0]["profileable"] is True


def test_other_rows_are_run_id_and_sequence() -> None:
    journal = _journal()
    _offer(journal, _http(), _child("sql"), _child("log"))
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert {row["type"]: row["id"] for row in rows} == {"REQUEST": "r1", "SQL": f"{RUN}-1", "LOG": f"{RUN}-2"}


def test_a_request_row_whose_id_is_withheld_takes_run_id_and_sequence() -> None:
    journal = _journal()
    _offer(journal, _http(), _http(request_id=f"r-{TOKEN}"))
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert sorted(row["id"] for row in rows) == sorted(["r1", f"{RUN}-1"])
    assert [row["profileable"] for row in rows if row["id"] == f"{RUN}-1"] == [False]


def test_row_ids_are_run_id_and_sequence_and_survive_eviction() -> None:
    journal = _journal(max_events=3)
    _offer(journal, *(_child("log", template=f"t{i}") for i in range(3)))
    before = {row["summary"]: row["id"] for row in feed_rows(journal, SETTINGS) or []}
    assert before == {"t0": f"{RUN}-0", "t1": f"{RUN}-1", "t2": f"{RUN}-2"}
    _offer(journal, *(_child("log", template=f"t{i}") for i in range(3, 6)))
    after = {row["summary"]: row["id"] for row in feed_rows(journal, SETTINGS) or []}
    assert after == {"t3": f"{RUN}-3", "t4": f"{RUN}-4", "t5": f"{RUN}-5"}
    _offer(journal, _child("log", template="t6"))
    kept = {row["summary"]: row["id"] for row in feed_rows(journal, SETTINGS) or []}
    assert kept == {"t4": f"{RUN}-4", "t5": f"{RUN}-5", "t6": f"{RUN}-6"}


def test_row_ids_are_not_reused_after_a_clear() -> None:
    journal = _journal()
    _offer(journal, _child("log", template="a"), _child("log", template="b"))
    assert sorted(row["id"] for row in feed_rows(journal, SETTINGS) or []) == [f"{RUN}-0", f"{RUN}-1"]
    journal.discard()
    _offer(journal, _child("log", template="c"), _child("log", template="d"))
    assert sorted(row["id"] for row in feed_rows(journal, SETTINGS) or []) == [f"{RUN}-2", f"{RUN}-3"]


def test_feed_rows_come_from_masked_events_only() -> None:
    journal = _journal()
    _offer(
        journal,
        _http(path=f"/owners/{TOKEN}/pets", thread=f"worker-{TOKEN}", traceId=TOKEN),
        _child("exception"),
        _child("log", template=f"login {TOKEN} refused", traceId=TOKEN),
        _child("sql", sql=f"select a from owner where name = '{TOKEN}'"),
    )
    rows = feed_rows(journal, SETTINGS)
    assert sorted(_types(rows)) == ["EXCEPTION", "LOG", "REQUEST", "SQL"]  # the rows exist first
    assert rows is not None
    assert TOKEN not in str(rows)
    shown = {row["type"]: row for row in rows}
    owner_path = journal.masked_events("http", (_http(path=f"/owners/{TOKEN}/pets"),))[0]["path"]
    assert shown["REQUEST"]["path"] == owner_path
    assert shown["EXCEPTION"]["path"] == owner_path
    assert shown["EXCEPTION"]["method"] == "GET"
    assert shown["REQUEST"]["correlationId"] is None
    assert (
        shown["LOG"]["summary"]
        == journal.masked_events("log", (_child("log", template=f"login {TOKEN} refused"),))[0]["template"]
    )
    clean = _journal()
    _offer(clean, _http(), _child("exception"))
    clean_rows = {row["type"]: row for row in feed_rows(clean, SETTINGS) or []}
    assert clean_rows["EXCEPTION"]["path"] == "/owners/7"  # positive control: a clean path shows
    assert clean_rows["REQUEST"]["thread"] == "worker-1"


def test_the_masked_set_is_the_returned_rows_owners_slowest_request_and_reduced_events() -> None:
    journal = _SpyJournal()
    _offer(
        journal,
        _http(status=None),  # a request the feed cannot render: never masked whole
        _http(),
        _child("exception"),
        _child("log", epochMillis=None),  # no time: no row
    )
    rows = feed_rows(journal, SETTINGS)
    assert sorted(_types(rows)) == ["EXCEPTION", "REQUEST"]
    window = {id(feed.event): feed.event for feed in journal.windows[-1].events}
    whole = [event for _, events in journal.masked for event in events if len(event) > 1]
    reduced = [event for _, events in journal.masked for event in events if len(event) <= 1]
    assert whole  # positive control: the spy saw the returned rows masked
    assert all(id(event) in window for event in whole)
    shown = {window[id(event)].get("source") for event in whole}
    assert shown == {"http", "exception"}
    unrendered = [e for e in window.values() if e.get("status", 0) is None or e.get("source") == "log"]
    assert len(unrendered) == 2
    assert all(id(event) not in {id(w) for w in whole} for event in unrendered)
    assert all(len(event) == 1 for event in reduced)


# ported: JournalActivityReportsTests.rowsOfADisabledPanelAreLeftOutAsThe1xFeedLeavesThemOut
# ported: JournalActivityReportsTests.rowsOfTheSourcesV2AddedAreLeftOutWhenTheirPanelIsDisabled
@pytest.mark.parametrize("source", ["http", "sql", "exception", "log", "mail", "ai"])
def test_rows_of_a_disabled_panel_are_left_out(source: str) -> None:
    journal = _journal()
    _family(journal)
    kinds = {"http": "REQUEST", "sql": "SQL", "exception": "EXCEPTION", "log": "LOG", "mail": "MAIL", "ai": "AI"}
    assert kinds[source] in _types(feed_rows(journal, SETTINGS, lambda panel: True))  # shown while enabled
    disabled = panel_of({"source": source})
    gated = _types(feed_rows(journal, SETTINGS, lambda panel: panel != disabled))
    assert kinds[source] not in gated
    assert len(gated) == 5


def test_a_failing_panel_predicate_hides_its_rows() -> None:
    def enabled(panel: str) -> bool:
        if panel == "sql-trace":
            raise RuntimeError("panel settings unreadable")
        return True

    journal = _journal()
    _offer(journal, _http(), _child("sql"))
    assert _types(feed_rows(journal, SETTINGS, enabled)) == ["REQUEST"]
    assert sorted(_types(feed_rows(journal, SETTINGS, lambda panel: True))) == ["REQUEST", "SQL"]


def _without(settings: SharpitSettings, panel: str) -> SharpitSettings:
    return dataclasses.replace(settings, panels={k: v for k, v in settings.panels.items() if k != panel})


def test_a_panel_missing_from_the_settings_hides_its_rows() -> None:
    journal = _journal()
    _offer(journal, _http(), _child("mail"))
    assert sorted(_types(feed_rows(journal, SETTINGS))) == ["MAIL", "REQUEST"]  # a known enabled panel yields rows
    assert panel_gate(SETTINGS)("email") is True
    assert panel_gate(_without(SETTINGS, "email"))("email") is False
    assert _types(feed_rows(journal, _without(SETTINGS, "email"))) == ["REQUEST"]


def test_a_source_whose_panel_is_unknown_gives_no_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _journal()
    _offer(journal, _http(), _child("mail"))
    assert sorted(_types(feed_rows(journal, SETTINGS))) == ["MAIL", "REQUEST"]  # positive control

    def unmapped_mail(event: Mapping[str, object]) -> str | None:
        return None if event.get("source") == "mail" else panel_of(event)

    monkeypatch.setattr(activity_feed, "panel_of", unmapped_mail)
    assert _types(feed_rows(journal, SETTINGS)) == ["REQUEST"]


def test_a_source_the_journal_does_not_record_gives_no_rows_and_no_error() -> None:
    journal = _journal(sources=["http"])  # its producers offer nothing else
    _offer(journal, _http())
    assert _types(feed_rows(journal, SETTINGS)) == ["REQUEST"]
    silent = _journal(sources=["gc"])
    _offer(silent, {"source": "gc", "epochMillis": EPOCH})
    assert feed_rows(silent, SETTINGS) == []
    assert feed_rows(silent, SETTINGS) is not None


def test_the_report_is_available_when_the_journal_records_and_the_exchange_buffer_is_off() -> None:
    # no BootUI test; covers JournalActivityReports.java:90-93 (availability follows the journal)
    journal = _journal()
    _offer(journal, _http(), _child("sql"))
    rows = feed_rows(journal, SETTINGS, lambda panel: panel != "http-exchanges")
    assert rows is not None
    assert _types(rows) == ["SQL"]


def test_a_malformed_journal_event_is_skipped_and_never_raises() -> None:
    journal = _journal()
    _offer(
        journal,
        _http(),
        {"source": "http"},
        {"source": "http", "status": "x", "durationNanos": "y", "epochMillis": "z", "requestId": 7},
        {"source": "sql", "sql": 5, "startedAt": 1, "durationNanos": [1]},
        {"source": "log", "template": ["a"], "level": 3, "epochMillis": 1},
        {"source": "exception", "epochMillis": 1, "exceptionClass": {"x": 1}, "groupId": 9},
        {"source": "mail", "recipients": "many", "sent": "no"},
        {"source": "ai", "model": 3, "finishReason": 4, "lengthLimited": "yes"},
        {"source": 12, "epochMillis": 1},
        {"epochMillis": 1},
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert [row["id"] for row in rows if row["type"] == "REQUEST"] == ["r1"]


# Task 9 removes these marks; applied after the definitions so each test's source is unchanged when they go
_TASK_9 = pytest.mark.xfail(strict=True, reason="Task 9")
test_feed_rows_returns_none_under_metadata_only_without_reading_the_ring = _TASK_9(
    test_feed_rows_returns_none_under_metadata_only_without_reading_the_ring
)
test_a_request_row_id_is_the_request_id_the_exchange_and_the_journal_share = _TASK_9(
    test_a_request_row_id_is_the_request_id_the_exchange_and_the_journal_share
)
test_other_rows_are_run_id_and_sequence = _TASK_9(test_other_rows_are_run_id_and_sequence)
test_a_request_row_whose_id_is_withheld_takes_run_id_and_sequence = _TASK_9(
    test_a_request_row_whose_id_is_withheld_takes_run_id_and_sequence
)
test_row_ids_are_run_id_and_sequence_and_survive_eviction = _TASK_9(
    test_row_ids_are_run_id_and_sequence_and_survive_eviction
)
test_row_ids_are_not_reused_after_a_clear = _TASK_9(test_row_ids_are_not_reused_after_a_clear)
test_feed_rows_come_from_masked_events_only = _TASK_9(test_feed_rows_come_from_masked_events_only)
test_the_masked_set_is_the_returned_rows_owners_slowest_request_and_reduced_events = _TASK_9(
    test_the_masked_set_is_the_returned_rows_owners_slowest_request_and_reduced_events
)
test_rows_of_a_disabled_panel_are_left_out = _TASK_9(test_rows_of_a_disabled_panel_are_left_out)
test_a_failing_panel_predicate_hides_its_rows = _TASK_9(test_a_failing_panel_predicate_hides_its_rows)
test_a_panel_missing_from_the_settings_hides_its_rows = _TASK_9(test_a_panel_missing_from_the_settings_hides_its_rows)
test_a_source_whose_panel_is_unknown_gives_no_rows = _TASK_9(test_a_source_whose_panel_is_unknown_gives_no_rows)
test_a_source_the_journal_does_not_record_gives_no_rows_and_no_error = _TASK_9(
    test_a_source_the_journal_does_not_record_gives_no_rows_and_no_error
)
test_the_report_is_available_when_the_journal_records_and_the_exchange_buffer_is_off = _TASK_9(
    test_the_report_is_available_when_the_journal_records_and_the_exchange_buffer_is_off
)
test_a_malformed_journal_event_is_skipped_and_never_raises = _TASK_9(
    test_a_malformed_journal_event_is_skipped_and_never_raises
)
