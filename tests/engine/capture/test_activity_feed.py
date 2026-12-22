"""The journal-fed Live Activity feed: exposure gate, selection, panel gate, row ids (scenarios S2, S4, S6, S7, S9,
S11b, S34).

Port of BootUI ``JournalActivityReports.report`` and ``JournalActivityFeed.render`` over the journal's bounded window.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import time
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from golden import ROOT as GOLDEN_ROOT
from golden import assert_parity
from sharpit.engine.capture import activity_feed
from sharpit.engine.capture.activity_feed import Feed, FeedFilter, RowDetails, panel_gate, render_feed
from sharpit.engine.capture.activity_shape import ENTRY_KEYS, KPI_KEYS
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import HttpExchangeBuffer, exchange_row, http_event
from sharpit.engine.capture.journal import FeedWindow, RuntimeJournal
from sharpit.engine.capture.request_journal import AiCallOwners, panel_of
from sharpit.engine.capture.routes import route_of
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.paging import BadRequest, parse_int_param
from sharpit.settings import SharpitSettings, load_settings

TOKEN = "sharpit-test-token-" + "4f1c9a"  # sharpit's own token: never shown, the canary of these tests
RUN = "run-1"
EPOCH = 1_700_000_000_000
SETTINGS = load_settings({}, {})


def feed_rows(
    journal: RuntimeJournal, settings: SharpitSettings, panel_enabled: Callable[[str], bool] | None = None
) -> list[dict[str, Any]] | None:
    """The unfiltered rows of ``render_feed``; ``None`` under ``METADATA_ONLY`` (D-metadata)."""
    feed = render_feed(journal, settings, panel_enabled=panel_enabled)
    return None if feed is None else feed.entries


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
    feed = render_feed(journal, SETTINGS, details=RowDetails.of([exchange]))
    assert feed is not None
    rows = feed.entries
    assert [row["type"] for row in rows] == ["REQUEST"]
    assert rows[0]["id"] == exchange["id"]
    assert rows[0]["id"] == event["requestId"]
    assert rows[0]["profileable"] is True  # the exchange buffer holds it (D-profileable)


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


def test_a_panel_missing_from_the_settings_hides_its_rows_whatever_the_predicate_says() -> None:
    journal = _journal()
    _offer(journal, _http(), _child("mail"))
    everything = feed_rows(journal, SETTINGS, lambda panel: True)
    assert sorted(_types(everything)) == ["MAIL", "REQUEST"]  # positive control: a known enabled panel yields rows
    assert _types(feed_rows(journal, _without(SETTINGS, "email"), lambda panel: True)) == ["REQUEST"]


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


# --- Task 10: parents and AI ownership (S13, S33) ---


def _traced_http(request_id: str, trace: str, epoch: int, millis: int = 50, **fields: object) -> dict[str, object]:
    return _http(request_id, traceId=trace, epochMillis=epoch, durationNanos=millis * 1_000_000, **fields)


def _ai_call(trace: str | None, epoch: int | None, **fields: object) -> dict[str, object]:
    timed = {} if epoch is None else {"epochMillis": epoch}
    return _child("ai", None, traceId=trace, durationNanos=45_000_000, **timed, **fields)


def _parents(rows: list[dict[str, Any]] | None, kind: str) -> list[str | None]:
    assert rows is not None
    return [row["parentId"] for row in rows if row["type"] == kind]


# ported: JournalActivityFeedTests.childrenNestUnderTheirRequestByRequestIdWhateverThreadTheyRanOn
def test_children_nest_under_their_request_by_request_id_whatever_the_thread() -> None:
    journal = _journal()
    _offer(
        journal,
        _child("sql", "r1", sql="select * from orders where id = ?", thread="worker-1"),
        _child("exception", "r1", exceptionClass="java.lang.IllegalState", groupId="g1", thread=None),
        _child("log", "r1", thread="other-thread"),
        _http("r1", path="/api/orders/42", routeTemplate="/api/orders/{id}", status=500, durationNanos=30_000_000),
        _child("sql", "r2", sql="select count(*) from audit", thread="worker-2"),
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    by_summary = {row["summary"]: row for row in rows}
    request = by_summary["GET /api/orders/42 → 500"]
    assert request["id"] == "r1"
    assert request["parentId"] is None
    assert by_summary["select * from orders where id = ?"]["parentId"] == "r1"
    assert by_summary["failed"]["parentId"] == "r1"
    assert by_summary["java.lang.IllegalState"]["parentId"] == "r1"
    assert by_summary["java.lang.IllegalState"]["path"] == "/api/orders/42"
    assert by_summary["select count(*) from audit"]["parentId"] is None  # its request has no row yet


def test_a_child_of_a_request_that_is_not_shown_has_no_parent() -> None:
    # no BootUI test; covers JournalActivityFeed.java:1059-1076
    journal = _journal()
    _offer(journal, _http("r1"), _child("sql", "r1"), _child("log", "r9"))
    assert _parents(feed_rows(journal, SETTINGS), "SQL") == ["r1"]  # positive control: a shown request is a parent
    assert _parents(feed_rows(journal, SETTINGS), "LOG") == [None]
    hidden = feed_rows(journal, SETTINGS, lambda panel: panel != "http-exchanges")
    assert _parents(hidden, "SQL") == [None]
    unrendered = _journal()
    _offer(unrendered, _http("r1", status=None), _child("sql", "r1"))
    assert _parents(feed_rows(unrendered, SETTINGS), "SQL") == [None]


def test_a_parent_id_is_the_id_the_request_row_shows() -> None:
    journal = _journal()
    withheld = f"r-{TOKEN}"
    _offer(journal, _http("r1"), _child("sql", "r1"), _http(withheld), _child("log", withheld))
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    ids = {row["id"] for row in rows}
    assert _parents(rows, "SQL") == ["r1"]
    assert all(parent in ids for parent in _parents(rows, "SQL"))
    assert _parents(rows, "LOG") == [None]  # a withheld request id joins nothing
    assert TOKEN not in str(rows)


# ported: JournalActivityFeedTests.aiCallsAreRowsNestedUnderTheRequestRecordedWithTheirTraceId
def test_ai_calls_are_rows_nested_under_the_request_recorded_with_their_trace_id() -> None:
    journal = _journal()
    _offer(
        journal,
        _ai_call("trace-1", 1_020, provider="openai", model="gpt-4o", inputTokens=1200, outputTokens=300,
                 finishReason="stop"),
        _ai_call("trace-1", 1_021, operation="embeddings", provider="openai", model="text-embedding-3",
                 inputTokens=40),
        _ai_call("trace-2", 1_022, provider="openai", model="gpt-4o", inputTokens=900, outputTokens=4096,
                 finishReason="length"),
        _ai_call("trace-3", 1_023, model=None, failed=True),
        _traced_http("r1", "trace-1", 1_010, method="POST", path="/api/chat", routeTemplate="/api/chat"),
    )  # fmt: skip
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    ai = sorted((row for row in rows if row["type"] == "AI"), key=lambda row: -row["timestamp"])
    assert [(row["summary"], row["detail"], row["severity"], row["parentId"]) for row in ai] == [
        ("chat", None, "ERROR", None),
        ("chat gpt-4o (openai)", "900 input tokens · 4096 output tokens · finish length", "WARN", None),
        ("embeddings text-embedding-3 (openai)", "40 input tokens", "OK", "r1"),
        ("chat gpt-4o (openai)", "1200 input tokens · 300 output tokens · finish stop", "OK", "r1"),
    ]


# ported: JournalActivityFeedTests.anAiCallStaysTopLevelWhenTheRequestsSharingItsTraceOverlapAtItsStart
def test_an_ai_call_stays_top_level_when_requests_sharing_its_trace_overlap_at_its_start() -> None:
    journal = _journal()
    _offer(
        journal,
        _traced_http("r1", "trace-1", 990),
        _traced_http("r2", "trace-1", 995),
        _ai_call("trace-1", 1_000),
        _traced_http("r3", "trace-2", 990),
        _ai_call("trace-2", 1_001),
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    parents = {row["timestamp"]: row["parentId"] for row in rows if row["type"] == "AI"}
    assert parents[1_001] == "r3"  # positive control: a call whose trace one request holds nests under it
    assert parents[1_000] is None


# ported: JournalActivityFeedTests.anAiCallNestsUnderTheRequestSharingItsTraceThatWasRunningWhenItStarted
def test_an_ai_call_nests_under_the_request_sharing_its_trace_that_was_running_when_it_started() -> None:
    journal = _journal()
    _offer(
        journal,
        _traced_http("r1", "trace-1", 1_000),
        _traced_http("r2", "trace-1", 2_000),
        _ai_call("trace-1", 2_010),
        _ai_call("trace-1", 1_010),
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert {row["timestamp"]: row["parentId"] for row in rows if row["type"] == "AI"} == {2_010: "r2", 1_010: "r1"}


# ported: JournalActivityFeedTests.anAiCallOfAnEvictedRequestIsNotClaimedByALaterRequestSharingItsTrace
def test_an_ai_call_of_an_evicted_request_is_not_claimed_by_a_later_request_sharing_its_trace() -> None:
    # r1, which made the call, was evicted; r2 shares its trace and its window holds the call's start
    journal = _journal(max_events=2)
    _offer(
        journal, _traced_http("r1", "trace-1", 1_000), _ai_call("trace-1", 1_010), _traced_http("r2", "trace-1", 1_005)
    )
    assert journal.evicted_request_of("trace-1") is True
    rows = feed_rows(journal, SETTINGS)
    assert sorted(_types(rows)) == ["AI", "REQUEST"]
    assert _parents(rows, "AI") == [None]
    kept = _journal(max_events=3)  # positive control: with r1 evicted by nothing, r2 alone holds the call
    _offer(kept, _ai_call("trace-1", 1_010), _traced_http("r2", "trace-1", 1_005))
    assert _parents(feed_rows(kept, SETTINGS), "AI") == ["r2"]


# ported: JournalActivityFeedTests.capturedAiCallsNestOnlyUnderTheRequestThatStartedTheirSpan
def test_captured_ai_calls_nest_only_under_the_request_that_started_their_span() -> None:
    # adapted: sharpit renders no rows for persistence (renderForCapture); a call that carries its request id nests
    # under that request by identity, outside its window too, and a call linked only by trace nests by the window
    journal = _journal()
    _offer(
        journal,
        _traced_http("r1", "trace-1", 1_010),
        _ai_call("trace-1", 1_020),
        _child("ai", "r1", traceId="trace-1", operation="embeddings", epochMillis=9_000),
        _ai_call("trace-1", 9_001),
    )
    rows = feed_rows(journal, SETTINGS)
    assert rows is not None
    assert {row["timestamp"]: row["parentId"] for row in rows if row["type"] == "AI"} == {
        1_020: "r1",
        9_000: "r1",
        9_001: None,
    }


class _OwnersSpy(AiCallOwners):
    """``AiCallOwners`` that records every mapping it is handed."""

    seen: list[Mapping[str, object]] = []

    def learn(self, event: Mapping[str, object]) -> None:
        self.seen.append(event)
        super().learn(event)

    def owner_of(self, event: Mapping[str, object]) -> str | None:
        self.seen.append(event)
        return super().owner_of(event)


def test_an_ai_call_without_an_epoch_is_placed_by_its_ring_stamp_and_owners_never_read_a_raw_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time_ns() // 1_000_000
    journal = _SpyJournal()
    _offer(
        journal,
        _traced_http("r1", "trace-1", now - 60_000, millis=1_000),  # over well before the call
        _traced_http("r2", "trace-1", now - 1_000, millis=120_000),  # running when the call was offered
        _ai_call("trace-1", None),
    )
    monkeypatch.setattr(_OwnersSpy, "seen", [])
    monkeypatch.setattr(activity_feed, "AiCallOwners", _OwnersSpy, raising=False)
    rows = feed_rows(journal, SETTINGS)
    assert _parents(rows, "AI") == ["r2"]
    assert _OwnersSpy.seen  # the spy saw the calls
    raw = {id(feed.event) for window in journal.windows for feed in window.events}
    assert all(id(event) not in raw for event in _OwnersSpy.seen)
    allowed = {"source", "requestId", "traceId", "executionId", "epochMillis", "durationNanos"}
    assert all(set(event) <= allowed for event in _OwnersSpy.seen)


# --- Task 11: N+1 from the shown SQL (S14, S27; D-nplus1) ---


def _select(request_id: str, sql: str, **fields: object) -> dict[str, object]:
    return _child("sql", request_id, sql=sql, **{"provenance": "EXECUTION", **fields})


def _flags(rows: list[dict[str, Any]] | None) -> dict[str, bool]:
    assert rows is not None
    return {row["id"]: row["sqlNPlusOneSuspected"] for row in rows if row["type"] == "REQUEST"}


def _threshold(value: int) -> SharpitSettings:
    return dataclasses.replace(SETTINGS, activity_n_plus_one_threshold=value)


class _RewritingJournal(_SpyJournal):
    """A journal whose masker shows a SQL statement as ``shows`` says: what the feed keys and tests a SELECT on."""

    def __init__(self, shows: Mapping[str, str], exposure: Exposure = Exposure.MASKED) -> None:
        super().__init__(exposure)
        self.shows = dict(shows)

    def masked_events(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[tuple[str, str | None], object] | None = None
    ) -> tuple[dict[str, object], ...]:
        held = tuple(events)
        masked = super().masked_events(source, held, memo)
        return tuple(
            {"sql": self.shows.get(str(raw["sql"]), shown["sql"])} if set(raw) == {"sql"} else shown
            for raw, shown in zip(held, masked, strict=True)
        )


# ported: JournalActivityFeedTests.aRequestRepeatingOneSelectAtTheThresholdIsFlaggedAsAnNPlusOne
def test_a_request_repeating_one_select_at_the_threshold_is_flagged_as_an_n_plus_one() -> None:
    journal = _journal()
    for _ in range(3):
        _offer(
            journal,
            _select("r1", "select * from lines   where order_id = ?"),
            _select("r2", "select * from lines where order_id = ?"),
        )
    _offer(journal, _select("r2", "update lines set qty = ?"), _http("r1"), _http("r2"), _http("r3"))
    rows = feed_rows(journal, _threshold(3))
    assert _flags(rows) == {"r1": True, "r2": True, "r3": False}
    assert rows is not None
    assert not any(row["sqlNPlusOneSuspected"] for row in rows if row["type"] != "REQUEST")
    assert _flags(feed_rows(journal, _threshold(4))) == {"r1": False, "r2": False, "r3": False}


# adapted: JournalActivityFeedTests.liveAndArchivedRequestsRecognizeTheSelectKeywordAfterSqlComments
# (sharpit derives the N+1 key from the shown SQL without re-lexing comments; this covers the SELECT keyword boundary)
def test_n_plus_one_ignores_statements_that_only_share_the_select_prefix() -> None:
    journal = _journal()
    for _ in range(3):
        _offer(
            journal,
            _select("read", "SELECT * from orders where id = ?"),
            _select("other", "select_into_orders(?)"),
            _select("prefixed", "selectx from orders"),
        )
    _offer(journal, _http("read"), _http("other"), _http("prefixed"))
    rows = feed_rows(journal, _threshold(3))
    assert _flags(rows) == {"read": True, "other": False, "prefixed": False}


def test_the_n_plus_one_key_derives_from_the_shown_sql() -> None:
    canary = _journal()  # statements differing only in a canary literal show alike: one key
    secrets_ = ("9f2c4e1a7b3d5f60", "1e8a6c2b4d9f0a37")  # canary literals, as tests/masking/test_journal_canary.py
    _offer(canary, *(_select("r1", f"select a from t where name = '{value}'") for value in secrets_), _http("r1"))
    rows = feed_rows(canary, _threshold(2))
    assert _flags(rows) == {"r1": True}
    assert all(value not in str(rows) for value in secrets_)
    full = _journal(Exposure.FULL)  # shown verbatim at FULL: two literals are two keys, a repeated one is one
    _offer(full, _select("r1", "select a from t where id = 1"), _select("r1", "select a from t where id = 2"))
    _offer(full, _select("r2", "select a from t where id = 3"), _select("r2", "select  a from t where id = 3"))
    _offer(full, _http("r1"), _http("r2"))
    assert _flags(feed_rows(full, _threshold(2))) == {"r1": False, "r2": True}
    off = RuntimeJournal(masker=Masker(Exposure.MASKED, False, token=TOKEN), run_id=RUN)  # secret masking off
    _offer(off, _select("r1", "select a from t where id = 1"), _select("r1", "select a from t where id = 1"))
    _offer(off, _http("r1"))
    assert _flags(feed_rows(off, _threshold(2))) == {"r1": True}
    raw_alike = "select a from t where id = ?"
    shown = _RewritingJournal({raw_alike: "/* withheld */"})  # a SELECT that does not show as one is not counted
    _offer(shown, _select("r1", raw_alike), _select("r1", raw_alike), _http("r1"))
    assert _flags(feed_rows(shown, _threshold(2))) == {"r1": False}
    apart = _RewritingJournal({"select b from t": "select b from t /* one */", "select  b from t": "select c from t"})
    _offer(apart, _select("r1", "select b from t"), _select("r1", "select  b from t"), _http("r1"))
    assert _flags(feed_rows(apart, _threshold(2))) == {"r1": False}  # raw alike after collapsing, shown apart
    assert "._sql(" not in inspect.getsource(activity_feed)


def test_the_n_plus_one_statements_are_masked_once_per_distinct_raw_statement() -> None:
    journal = _SpyJournal()
    statements = ["select a from t", "select b from t", "select c from t"]
    for _ in range(4):
        _offer(journal, *(_select("r1", sql) for sql in statements))
    _offer(journal, _http("r1"))
    assert _flags(feed_rows(journal, _threshold(4))) == {"r1": True}
    reduced = [str(event["sql"]) for _, events in journal.masked for event in events if set(event) == {"sql"}]
    assert sorted(reduced) == sorted(statements)


def test_a_statement_that_was_not_executed_is_not_counted() -> None:
    # no BootUI test; covers JournalActivityFeed.java:218-223
    executed = _journal()
    _offer(executed, _select("r1", "select a from t"), _select("r1", "select a from t"), _http("r1"))
    assert _flags(feed_rows(executed, _threshold(2))) == {"r1": True}  # positive control
    prepared = _journal()
    _offer(prepared, *(_select("r1", "select a from t", executed=False) for _ in range(2)), _http("r1"))
    _offer(prepared, *(_select("r2", "select a from t", provenance="PREPARATION") for _ in range(2)), _http("r2"))
    assert _flags(feed_rows(prepared, _threshold(2))) == {"r1": False, "r2": False}
    orphan = _journal()
    _offer(orphan, *(_select(f"r-{TOKEN}", "select a from t") for _ in range(2)), _http(f"r-{TOKEN}"))
    assert set(_flags(feed_rows(orphan, _threshold(2))).values()) == {False}


def test_a_long_key_is_hashed_and_sixteen_keys_are_kept_per_request() -> None:
    # no BootUI test; covers JournalActivityFeed.java:83-84,1250-1272
    selects: dict[str, int] = {}
    long_key = "select " + "x" * 600
    assert activity_feed.count_select(selects, long_key) is True
    assert activity_feed.count_select(selects, long_key) is True
    assert selects == {hashlib.sha256(long_key.encode()).hexdigest(): 2}
    short = "select " + "y" * 505  # 512 characters: kept as it is
    assert activity_feed.count_select(selects, short) is True
    assert selects[short] == 1
    for i in range(14):
        for _ in range(3):
            activity_feed.count_select(selects, f"select {i}")
    assert len(selects) == 16
    assert activity_feed.count_select(selects, "select new") is False  # the seventeenth replaces the least frequent
    assert len(selects) == 16
    assert short not in selects
    assert selects["select new"] == 1


def test_window_cut_undercounts_n_plus_one_for_a_cut_request(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _journal()
    _offer(journal, *(_select("r1", "select a from t") for _ in range(5)), _http("r1"))
    assert _flags(feed_rows(journal, _threshold(3))) == {"r1": True}  # positive control: the whole request
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 3)  # the edge cuts three of its five statements
    rows = feed_rows(journal, _threshold(3))
    assert _flags(rows) == {"r1": False}
    assert sorted(_types(rows)) == ["REQUEST", "SQL", "SQL"]


# --- Task 13: filters, order, cap, route label (S5, S5b, S15, S35) ---


def _feed(
    journal: RuntimeJournal, settings: SharpitSettings = SETTINGS, limit: int | None = None, **query: Any
) -> Feed:
    feed = render_feed(journal, settings, FeedFilter.of(**query), limit)
    assert feed is not None
    return feed


def _ids(
    journal: RuntimeJournal, settings: SharpitSettings = SETTINGS, limit: int | None = None, **query: Any
) -> list[str]:
    return [row["id"] for row in _feed(journal, settings, limit, **query).entries]


def _reduced(journal: _SpyJournal, field: str) -> list[dict[str, object]]:
    """The events the spy saw masked that are not events of the last window and carry ``field``."""
    window = {id(feed.event) for feed in journal.windows[-1].events}
    return [event for _, events in journal.masked for event in events if id(event) not in window and field in event]


class _ShowingJournal(_SpyJournal):
    """A journal whose masker shows the value ``raw`` of ``field`` as ``shows[(field, raw)]`` in every masked event."""

    def __init__(self, shows: Mapping[tuple[str, str], str]) -> None:
        super().__init__()
        self.shows = dict(shows)

    def masked_events(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[tuple[str, str | None], object] | None = None
    ) -> tuple[dict[str, object], ...]:
        masked = super().masked_events(source, events, memo)
        return tuple(
            {key: self.shows.get((key, value), value) if isinstance(value, str) else value for key, value in e.items()}
            for e in masked
        )


# adapted: JournalActivityFeedTests.filtersSelectARouteARequestARunWorkOutsideRequestsTypeSeveritySinceAndLimit (the
# BootUI case resolves a missing template with RouteTemplateResolver, which sharpit does not have, so the fixture
# supplies routeTemplate; a log on no request stands for the scheduled run, a source sharpit does not render)
def test_filters_select_a_route_a_request_a_run_work_outside_requests_type_severity_since_and_limit() -> None:
    journal = _journal()
    _offer(
        journal,
        _child("sql", "r1", sql="select 1", startedAt=1_000),
        _http("r1", path="/api/customers/7", routeTemplate="/api/customers/{id}", epochMillis=1_001),
        _child("sql", "r2", sql="select 2", startedAt=1_002, failed=True),
        _http("r2", path="/api/orders/9", routeTemplate="/api/orders/{id}", epochMillis=1_003),
        _child("log", None, epochMillis=1_004, thread="scheduling-1"),
        _child("sql", None, sql="select 3", startedAt=1_005, thread="pool-1-thread-1"),
    )
    assert _ids(journal, route="GET /api/customers/{id}") == ["r1", f"{RUN}-0"]  # with the request's children
    assert _ids(journal, route="/api/orders/{id}") == ["r2", f"{RUN}-2"]
    assert _ids(journal, request_id="r2") == ["r2", f"{RUN}-2"]
    assert _ids(journal, no_request=True) == [f"{RUN}-5", f"{RUN}-4"]
    assert _ids(journal, run="another-run") == []
    assert len(_ids(journal, run=RUN)) == 6
    assert _ids(journal, type="sql", severity="error") == [f"{RUN}-2"]
    assert _ids(journal, since=1_003) == [f"{RUN}-5", f"{RUN}-4"]  # strictly after
    assert len(_ids(journal, limit=2)) == 2


def test_the_request_id_filter_matches_the_id_the_row_shows() -> None:
    # no BootUI test; covers JournalActivityFeed.java:1326-1358
    journal = _journal()
    hidden = f"r-{TOKEN}"
    _offer(journal, _http("r1"), _child("log", "r1"), _http(hidden), _child("log", hidden))
    rows = _feed(journal).entries
    assert len(rows) == 4  # positive control: every row is shown unfiltered
    assert _ids(journal, request_id="r1") == [f"{RUN}-1", "r1"]
    assert _ids(journal, request_id=hidden) == []  # a withheld id selects nothing
    withheld_row = next(row["id"] for row in rows if row["type"] == "REQUEST" and row["id"] != "r1")
    assert withheld_row == f"{RUN}-2"
    assert _ids(journal, request_id=withheld_row) == []  # a row id that is not a request id selects nothing


def test_rows_are_ordered_by_time_then_sequence_newest_first() -> None:
    journal = _journal()
    _offer(
        journal,
        _child("log", template="late", epochMillis=EPOCH + 10),
        _child("log", template="early", epochMillis=EPOCH + 5),
        _child("log", template="tie-a", epochMillis=EPOCH + 7),
        _child("log", template="tie-b", epochMillis=EPOCH + 7),
    )
    assert [row["summary"] for row in _feed(journal).entries] == ["late", "tie-b", "tie-a", "early"]


# adapted: JournalActivityReportsTests.aReportReturnsTheDefaultNumberOfEntriesAndNeverMoreThanTheMaximum (BootUI caps
# at 5,000 and expects 205 entries for a limit of 1,000,000; here the cap is activity_max_entries, D-limit)
def test_the_limit_is_capped_at_activity_max_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _journal()
    default = SETTINGS.activity_max_entries
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", default + 10)  # the window holds more than the page
    _offer(journal, *(_http(f"r{i}") for i in range(default + 5)))
    assert len(_feed(journal).entries) == default
    assert len(_feed(journal, limit=0).entries) == default
    assert len(_feed(journal, limit=3).entries) == 3
    assert len(_feed(journal, limit=1_000_000).entries) == default
    wider = dataclasses.replace(SETTINGS, activity_max_entries=default + 5)
    assert len(_feed(journal, wider, limit=1_000_000).entries) == default + 5


def test_characterization_a_non_numeric_limit_is_the_400_invalid_limit_parameter() -> None:
    assert parse_int_param("25", "limit") == 25  # positive control
    with pytest.raises(BadRequest) as raised:
        parse_int_param("ten", "limit")
    assert str(raised.value) == "Invalid 'limit' parameter"


def test_a_run_filter_of_another_run_returns_no_entries_and_the_type_counts() -> None:
    journal = _journal()
    _family(journal)
    assert len(_feed(journal, run=RUN).entries) == 6  # positive control: the journal's own run shows every row
    feed = _feed(journal, run="another-run")
    assert feed.entries == []
    assert feed.type_counts == {"REQUEST": 1, "SQL": 1, "EXCEPTION": 1, "LOG": 1, "MAIL": 1, "AI": 1}


def test_route_filter_matches_the_masked_label_for_templated_and_fallback_events() -> None:
    journal = _journal()
    canary_path = f"/owners;jsessionid={TOKEN}/pets"
    _offer(journal, _http("r1"), _http("r2", path=canary_path, routeTemplate=None), _child("log", "r2"))
    assert _ids(journal, route="GET /owners/{id}") == ["r1"]
    assert _ids(journal, route="/owners/{id}") == ["r1"]
    shown_path = journal.masked_events("http", ({"path": canary_path},))[0]["path"]
    assert isinstance(shown_path, str)
    shown_label, raw_label = route_of(None, shown_path)[0], route_of(None, canary_path)[0]
    assert shown_label != raw_label
    assert _ids(journal, route=f"GET {raw_label}") == []  # the raw label never decides a match
    rows = _feed(journal, route=f"GET {shown_label}").entries
    assert [row["id"] for row in rows] == [f"{RUN}-2", "r2"]
    assert TOKEN not in str(rows)


def test_the_route_label_is_derived_from_the_shown_method_path_and_template() -> None:
    journal = _ShowingJournal({("routeTemplate", "/owners/{id}"): "/pets/{id}", ("method", "post"): "PATCH"})
    _offer(
        journal,
        _http("r1", route="GET /stored/{id}"),  # the stored route string disagrees with the template
        _http("r2", method="post", path="/carts/12", routeTemplate=None, route="POST /stored"),
    )
    assert _ids(journal, route="GET /pets/{id}") == ["r1"]  # the shown template
    assert _ids(journal, route="GET /owners/{id}") == []  # the raw template
    assert _ids(journal, route="GET /stored/{id}") == []  # the stored route is never read
    assert _ids(journal, route="PATCH /carts/{value}") == ["r2"]  # the shown method and the path masked as a route
    assert _ids(journal, route="POST /carts/{value}") == []
    assert _ids(journal, route="POST /stored") == []


def test_blank_filters_are_normalized_to_none_before_the_journal_only_check() -> None:
    blank = FeedFilter.of(type=" ", severity="", route="  ", run="\t", request_id=" ", no_request="false")
    assert blank == FeedFilter()
    assert blank.journal_only is False
    assert FeedFilter.of(route=" GET /a ").route == "GET /a"
    assert FeedFilter.of(no_request=" TRUE ").no_request is True
    assert FeedFilter.of(no_request=" TRUE ").journal_only is True
    assert FeedFilter.of(run=" run-1 ").journal_only is True
    journal = _journal()
    _family(journal)
    assert len(_feed(journal, route=" ", run=" ", request_id=" ", no_request=" ").entries) == 6


@pytest.mark.parametrize("space", [" ", " ", " ", "\u0085"])
def test_a_filter_of_only_a_space_java_does_not_call_blank_is_kept_as_bootui_keeps_it(space: str) -> None:
    # adapted from: BlankStrings.blankToNullTrimmed: String.isBlank (Character.isWhitespace), String.trim (<= U+0020)
    kept = FeedFilter.of(route=f" {space} ")
    assert kept.route == space
    assert kept.journal_only is True
    # adapted from: Spring StringToBooleanConverter - String.trim, so a boolean padded with this space is no boolean
    assert activity_feed.no_request_flag(f"true{space}") is None


def test_a_route_filter_masks_only_the_distinct_route_labels_of_the_window() -> None:
    journal = _SpyJournal()
    _offer(journal, *(_http(f"r{i}", path=f"/owners/{i}") for i in range(20)))
    _offer(journal, *(_http(f"p{i}", path="/pets", routeTemplate=None) for i in range(10)))
    assert len(_feed(journal, route="GET /owners/{id}").entries) == 20
    labels = _reduced(journal, "method")
    assert labels  # it saw at least one
    assert len(labels) <= 2  # two distinct labels, never one per event


def test_the_masked_set_adds_only_the_route_labels_the_filter_needs() -> None:
    def fixture() -> _SpyJournal:
        journal = _SpyJournal()
        _offer(journal, _http("r1"), _http("r2", path="/pets", routeTemplate=None, durationNanos=1_000_000))
        _offer(journal, _child("log", "r1"))
        return journal

    routed = fixture()
    assert _ids(routed, route="GET /owners/{id}") == [f"{RUN}-2", "r1"]
    assert sorted(sorted(event) for event in _reduced(routed, "method")) == [
        ["method", "path"],
        ["method", "routeTemplate"],
    ]
    window = {id(feed.event): feed.event for feed in routed.windows[-1].events}
    whole = {id(event) for _, events in routed.masked for event in events if id(event) in window}
    assert sorted(str(window[key].get("source")) for key in whole) == ["http", "log"]  # the returned rows only
    plain = fixture()
    assert len(_feed(plain).entries) == 3  # positive control: the rows exist without a route filter
    assert len(_reduced(plain, "method")) < len(_reduced(routed, "method"))  # no label is masked without the filter


def test_type_severity_and_since_are_decided_from_decisions_and_never_from_raw_text() -> None:
    journal = _ShowingJournal({("level", "ERROR"): "WARN"})
    _offer(journal, _child("log", None, type="SQL"), _child("mail", None))
    rows = _feed(journal).entries
    assert {row["type"]: row["severity"] for row in rows} == {"LOG": "WARN", "MAIL": "OK"}  # the shown level decides
    assert _ids(journal, severity="error") == []  # the raw level is ERROR
    assert _ids(journal, severity=" Warn ") == [f"{RUN}-0"]
    assert _ids(journal, type="sql") == []  # a raw text field named type never decides
    assert _ids(journal, type="log") == [f"{RUN}-0"]
    stamp = next(feed.stamp for feed in journal.feed_window({"mail"}, 10).events)
    assert _ids(journal, type="mail", since=stamp - 1) == [f"{RUN}-1"]  # the mail row's time is the ring stamp
    assert _ids(journal, type="mail", since=stamp) == []


# --- Task 14: typeCounts, KPIs and the window warning (S6b, S25, S26; D-warning) ---


def _window_warning(searched: int, retained: int) -> str:
    return (
        f"Searched the newest {searched} of {retained} retained entries; older ones may match too. Narrow the query, "
        "or open Live Activity."
    )


# ported: JournalActivityFeedTests.kpisAreComputedFromTheRetainedEvents (the REST client, cache and scheduled cases
# are left out: sharpit's journal records none of those sources)
def test_kpis_are_computed_from_the_retained_events() -> None:
    journal = _journal()
    _offer(
        journal,
        _http("r1", path="/api/a", routeTemplate="/api/a", durationNanos=10_000_000, epochMillis=EPOCH),
        _http(
            "r2",
            path="/api/b/1",
            routeTemplate="/api/b/{id}",
            status=500,
            durationNanos=90_000_000,
            epochMillis=EPOCH + 60_000,
        ),
        _child("sql", "r1", durationNanos=7_000_000, startedAt=EPOCH + 1),
        _child("exception", "r1", groupId="g1", epochMillis=EPOCH + 6),
        _child("exception", "r2", groupId="g1", epochMillis=EPOCH + 7),
    )
    feed = render_feed(journal, SETTINGS, health="UP")
    assert feed is not None
    kpis = feed.kpis
    assert kpis["requestsPerMinute"] == 2
    assert kpis["errorRatePercent"] == 50
    assert kpis["latencySampleCount"] == 2
    assert kpis["slowestEndpoint"] == "/api/b/1"
    assert kpis["slowestEndpointMs"] == 90
    assert kpis["slowestEndpointRoute"] == "/api/b/{id}"
    assert kpis["slowestEndpointRouteId"] == "GET /api/b/{id}"
    assert kpis["slowestQueryMs"] == 7
    assert kpis["activeExceptionCount"] == 1  # distinct shown group ids
    assert kpis["restCallErrorRatePercent"] is None
    assert kpis["cacheHitRatioPercent"] is None
    assert kpis["scheduledTaskFailureCount"] == 0
    assert kpis["healthStatus"] == "UP"
    empty = render_feed(_journal(), SETTINGS)
    assert empty is not None
    assert empty.kpis["p50LatencyMs"] is None


def test_disabled_panel_rows_do_not_count_in_type_counts_or_kpis() -> None:
    journal = _journal()
    _family(journal)
    every = render_feed(journal, SETTINGS, panel_enabled=lambda panel: True)
    assert every is not None
    assert every.type_counts["SQL"] == 1  # positive control: counted while enabled
    assert every.kpis["slowestQueryMs"] == 1
    assert every.kpis["latencySampleCount"] == 1
    sql_panel, http_panel = panel_of({"source": "sql"}), panel_of({"source": "http"})
    gated = render_feed(journal, SETTINGS, panel_enabled=lambda panel: panel not in {sql_panel, http_panel})
    assert gated is not None
    assert "SQL" not in gated.type_counts
    assert "REQUEST" not in gated.type_counts
    assert gated.kpis["slowestQueryMs"] is None
    assert gated.kpis["sqlPerMinute"] == 0
    assert gated.kpis["latencySampleCount"] == 0
    assert gated.kpis["slowestEndpoint"] is None


def test_type_counts_and_kpis_cover_the_window_and_an_unfiltered_read_carries_no_window_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # adapted from: McpAgentViews.java:249-256,283-293 (the sentence only on a filtered agent read) and
    # JournalActivityReports.java:114-120 (the report itself carries no warning) (D-warning)
    journal = _journal()
    _offer(journal, *(_http(f"r{i}", epochMillis=EPOCH + i) for i in range(5)))
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 3)  # the ring is longer than the window
    cut = render_feed(journal, SETTINGS)
    assert cut is not None
    assert cut.type_counts == {"REQUEST": 3}
    assert cut.kpis["latencySampleCount"] == 3
    assert cut.warnings == []
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 10)  # the ring is shorter than the window
    whole = render_feed(journal, SETTINGS)
    assert whole is not None
    assert whole.type_counts == {"REQUEST": 5}
    assert whole.kpis["latencySampleCount"] == 5
    assert whole.warnings == []


def test_the_slowest_endpoint_is_masked_and_only_that_event_is_masked_for_it() -> None:
    journal = _SpyJournal()
    secret_path = f"/owners/{TOKEN}/pets"
    _offer(
        journal,
        _http("r1", path=secret_path, routeTemplate=None, durationNanos=90_000_000),
        _http("r2", durationNanos=1_000_000),
        _child("log", None),
    )
    feed = render_feed(journal, SETTINGS, FeedFilter.of(type="log"))
    assert feed is not None
    assert [row["type"] for row in feed.entries] == ["LOG"]
    shown_path = journal.masked_events("http", ({"path": secret_path},))[0]["path"]
    assert feed.kpis["slowestEndpoint"] == shown_path
    assert TOKEN not in str(feed.kpis)
    window = {id(event.event): event.event for event in journal.windows[-1].events}
    whole = [window[id(event)] for _, events in journal.masked for event in events if id(event) in window]
    assert sorted((str(event["source"]), event.get("requestId")) for event in whole) == [("http", "r1"), ("log", None)]


def test_the_slowest_endpoint_route_source_comes_from_route_of_over_the_shown_template_and_path() -> None:
    templated = _journal()
    _offer(templated, _http("r1", durationNanos=90_000_000), _http("r2", path="/pets", routeTemplate=None))
    kpis = (render_feed(templated, SETTINGS) or pytest.fail("no feed")).kpis
    assert kpis["slowestEndpointRoute"] == "/owners/{id}"
    assert kpis["slowestEndpointRouteSource"] == "FRAMEWORK_TEMPLATE"
    observed = _ShowingJournal({("path", "/carts/12"): "/baskets/12"})
    _offer(observed, _http("r1", path="/carts/12", routeTemplate=None, durationNanos=90_000_000), _http("r2"))
    kpis = (render_feed(observed, SETTINGS) or pytest.fail("no feed")).kpis
    assert kpis["slowestEndpoint"] == "/baskets/12"  # the shown path
    assert kpis["slowestEndpointRoute"] == route_of(None, "/baskets/12")[0]
    assert kpis["slowestEndpointRouteId"] == f"GET {route_of(None, '/baskets/12')[0]}"
    assert kpis["slowestEndpointRouteSource"] == "MASKED_PATH"


def test_kpis_skip_events_without_a_time_or_duration_and_count_only_executed_sql() -> None:
    journal = _journal()
    _offer(
        journal,
        _http("r1", durationNanos=4_000_000),
        _http("r2", durationNanos=None),  # no duration: not a latency sample
        _http("r3", epochMillis=None),  # no time: not a latency sample
        _select("r1", "select a from t", durationNanos=3_000_000, startedAt=EPOCH + 1),
        _select("r1", "select b from t", durationNanos=9_000_000, executed=False),
        _select("r1", "select c from t", durationNanos=8_000_000, provenance="PREPARATION"),
        _select("r1", "select d from t", durationNanos=None, startedAt=EPOCH + 1),  # a time, no duration
        _select("r1", "select e from t", durationNanos=5_000_000, startedAt=None),  # a duration, no time
    )
    feed = render_feed(journal, SETTINGS)
    assert feed is not None
    assert feed.kpis["latencySampleCount"] == 1
    assert feed.kpis["slowestEndpointMs"] == 4
    assert feed.kpis["slowestQueryMs"] == 5  # executed only: the unexecuted (9) and prepared (8) are left out
    assert feed.kpis["sqlPerMinute"] == 2  # the executed statements with a time, at one instant


def test_the_report_carries_the_runtime_journal_source() -> None:
    journal = _journal()
    _family(journal)
    feed = render_feed(journal, SETTINGS)
    assert feed is not None
    assert feed.entries  # positive control: journal rows
    assert feed.sources == ["Runtime journal"]


def test_journal_feed_report_keys_sources_and_golden_shape() -> None:
    journal = _journal()
    _family(journal)
    feed = render_feed(journal, SETTINGS)
    assert feed is not None
    assert len(feed.entries) == 6
    assert all(set(entry) == set(ENTRY_KEYS) for entry in feed.entries)
    assert sorted(feed.kpis) == sorted(KPI_KEYS)
    assert feed.sources == ["Runtime journal"]
    assert feed.warnings == []
    golden_counts = json.loads((GOLDEN_ROOT / "activity" / "captured.json").read_text(encoding="utf-8"))["typeCounts"]
    report = {
        "available": True,
        "entries": feed.entries,
        "typeCounts": {**golden_counts, **feed.type_counts},
        "kpis": feed.kpis,
        "sources": feed.sources,
        "warnings": feed.warnings,
        "pageInfo": None,
        "persistenceOption": None,
        "origins": [],
    }
    assert_parity("activity", "captured", report)


# --- Task 15: row details and profileable (S8, S30, S31) ---
# The BootUI case for the four tests below (exception and principal only, D-details):
# ported: JournalActivityFeedTests.liveRowsAreCompletedWithTheMaskedDetailTheBuffersStillHoldJoinedByIdentity


def _by_type(feed: Feed | None) -> dict[str, list[dict[str, Any]]]:
    assert feed is not None
    rows: dict[str, list[dict[str, Any]]] = {}
    for row in feed.entries:
        rows.setdefault(row["type"], []).append(row)
    return rows


def test_a_request_row_carries_the_principal_the_exchange_buffer_holds() -> None:
    journal = _journal()
    _offer(journal, _http("r1", epochMillis=EPOCH), _http("r2", epochMillis=EPOCH + 1))
    exchanges = [{"id": "r1", "principal": "admin"}, {"id": "r2", "principal": " "}]
    detailed = _by_type(render_feed(journal, SETTINGS, details=RowDetails.of(exchanges)))["REQUEST"]
    assert {row["id"]: row["securedPrincipal"] for row in detailed} == {"r1": "admin", "r2": None}
    plain = _by_type(render_feed(journal, SETTINGS))["REQUEST"]
    assert [row["securedPrincipal"] for row in plain] == [None, None]  # without details, metadata only


def test_an_exception_row_gets_its_message_and_location_while_the_store_holds_the_group() -> None:
    journal = _journal()
    _offer(
        journal,
        _child("exception", "r1", groupId="g1", exceptionClass="ValueError", epochMillis=EPOCH + 1),
        _child("exception", "r1", groupId="g2", exceptionClass="KeyError", epochMillis=EPOCH + 2),
        _child("exception", "r1", groupId="evicted", exceptionClass="OSError", epochMillis=EPOCH + 3),
        _http("r1"),
    )
    groups = {"g1": {"message": "boom ****", "location": "orders.py:42"}, "g2": {"message": " ", "location": "a.py:7"}}
    plain = {row["exceptionGroupId"]: row for row in _by_type(render_feed(journal, SETTINGS))["EXCEPTION"]}
    details = RowDetails.of(None, groups.get)
    shown = {
        row["exceptionGroupId"]: row for row in _by_type(render_feed(journal, SETTINGS, details=details))["EXCEPTION"]
    }
    assert (shown["g1"]["summary"], shown["g1"]["detail"]) == (f"{plain['g1']['summary']}: boom ****", "orders.py:42")
    assert (shown["g2"]["summary"], shown["g2"]["detail"]) == (plain["g2"]["summary"], "a.py:7")  # a blank message
    assert (shown["evicted"]["summary"], shown["evicted"]["detail"]) == (
        plain["evicted"]["summary"],
        plain["evicted"]["detail"],
    )


def test_a_row_whose_evidence_the_buffers_no_longer_hold_keeps_its_metadata() -> None:
    journal = _journal()
    _family(journal)
    plain = render_feed(journal, SETTINGS)
    assert plain is not None
    assert len(plain.entries) == 6  # positive control: every row is shown
    empty = render_feed(journal, SETTINGS, details=RowDetails.of([], lambda group_id: None))
    assert empty is not None
    # every row keeps its metadata; a request whose exchange is gone is no longer profileable
    expected = [{**row, "profileable": False} if row["type"] == "REQUEST" else row for row in plain.entries]
    assert empty.entries == expected


def test_a_request_row_is_not_profileable_once_the_exchange_buffer_dropped_it() -> None:
    journal = _journal()
    buffer = HttpExchangeBuffer(2)
    for i in range(3):
        journal.offer(_http(f"r{i}", epochMillis=EPOCH + i))
        buffer.add({"id": f"r{i}", "principal": None})
    rows = _by_type(render_feed(journal, SETTINGS, details=RowDetails.of(buffer.rows())))["REQUEST"]
    assert {row["id"]: row["profileable"] for row in rows} == {"r0": False, "r1": True, "r2": True}
    off = _by_type(render_feed(journal, SETTINGS))["REQUEST"]  # the exchange buffer is off
    assert {row["profileable"] for row in off} == {False}


# --- Task 16: free-text scan over a bounded window (S3, S28; D-q) ---
SECRET = "9f2c4e1a7b3d5f60"  # a canary literal the masker hides after "password=" while secret masking is on


class _MemoSpyJournal(_SpyJournal):
    """A spy that also records the memo each masked read received."""

    def __init__(self) -> None:
        super().__init__()
        self.memos: list[object] = []

    def masked_events(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[tuple[str, str | None], object] | None = None
    ) -> tuple[dict[str, object], ...]:
        self.memos.append(memo)
        return super().masked_events(source, events, memo)


def test_free_text_query_matches_masked_text_so_a_secret_finds_nothing() -> None:
    template = f"login password={SECRET} refused"
    masked = _journal()
    _offer(masked, _child("log", None, template=template))
    assert _ids(masked) == [f"{RUN}-0"]  # positive control: the row exists
    assert _ids(masked, text=SECRET) == []  # the secret is not in the masked text
    assert _ids(masked, text="password=******") == [f"{RUN}-0"]  # a fragment of the masked text finds it
    off = RuntimeJournal(masker=Masker(Exposure.MASKED, False, token=TOKEN), run_id=RUN)
    _offer(off, _child("log", None, template=template))
    assert _ids(off, text=SECRET) == [f"{RUN}-0"]  # shown with secret masking off, so found


# ported: JournalActivityReportsTests.anAgentTextQueryFindsAMatchOlderThanTheNewestDefaultPage
def test_a_text_query_finds_a_match_older_than_the_default_page_inside_the_text_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = _journal()
    _offer(journal, _http("r-old", path="/old-report", routeTemplate="/old-report", epochMillis=EPOCH))
    count = SETTINGS.activity_max_entries + 50
    _offer(journal, *(_http(f"r{i}", path="/a", routeTemplate="/a", epochMillis=EPOCH + 1 + i) for i in range(count)))
    monkeypatch.setattr(activity_feed, "FEED_WINDOW_EVENTS", 100)  # the default read does not reach r-old
    monkeypatch.setattr(activity_feed, "TEXT_WINDOW_EVENTS", count + 1)  # the text window does
    assert "r-old" not in _ids(journal, limit=1_000_000)
    feed = _feed(journal, limit=25, text="/old-report")
    assert [row["path"] for row in feed.entries] == ["/old-report"]
    assert feed.warnings == []


def test_a_text_query_names_its_window_when_older_events_were_not_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    # no BootUI test; covers McpAgentViews.java:285-293
    journal = _journal()
    _offer(journal, *(_child("log", None, template=f"failed {i}", epochMillis=EPOCH + i) for i in range(5)))
    monkeypatch.setattr(activity_feed, "TEXT_WINDOW_EVENTS", 3)
    feed = render_feed(journal, SETTINGS, FeedFilter.of(text="failed"), window_warning=True)
    assert feed is not None
    assert [row["summary"] for row in feed.entries] == ["failed 4", "failed 3", "failed 2"]
    assert feed.warnings == [_window_warning(3, 5)]
    assert _feed(journal, text="failed").warnings == []  # only the agent read asks for the sentence (D-warning)


def test_a_text_query_masks_the_text_window_once_with_one_shared_memo() -> None:
    def fixture() -> _MemoSpyJournal:
        journal = _MemoSpyJournal()
        _offer(journal, _child("sql", "r1", sql="select x from owner"), _child("sql", "r1", sql="select x from owner"))
        _offer(journal, _child("exception", "r1"), _child("log", "r1", template="owner lookup failed"), _http("r1"))
        return journal

    journal = fixture()
    rows = _feed(journal, _threshold(2), text="owner").entries
    # the EXCEPTION row matches through the path of the request it was raised in
    assert sorted(row["type"] for row in rows) == ["EXCEPTION", "LOG", "REQUEST", "SQL", "SQL"]
    window = journal.windows[-1].events
    sources = {str(feed.event["source"]) for feed in window}
    assert len(journal.masked) == len(sources)  # one masked read per source: decide, N+1 and rendering add none
    masked_count = sum(len(events) for _, events in journal.masked)
    assert 1 <= masked_count <= len(window)
    assert len({id(memo) for memo in journal.memos}) == 1
    assert journal.memos[0] is not None
    plain = {row["id"]: row for row in _feed(fixture(), _threshold(2)).entries}
    assert all(row == plain[row["id"]] for row in rows)  # the text read shows each row as the default read does


def test_a_text_query_matches_the_exception_message_and_location_added_by_the_row_details() -> None:
    journal = _journal()
    _offer(journal, _child("exception", "r1", groupId="g1"), _http("r1"))
    details = RowDetails.of(None, {"g1": {"message": "boom happened", "location": "orders.py:42"}}.get)
    feed = render_feed(journal, SETTINGS, FeedFilter.of(text="boom"), details=details)
    assert feed is not None
    assert [row["type"] for row in feed.entries] == ["EXCEPTION"]
    located = render_feed(journal, SETTINGS, FeedFilter.of(text="orders.py"), details=details)
    assert located is not None
    assert [row["type"] for row in located.entries] == ["EXCEPTION"]
    assert _ids(journal, text="boom") == []  # without the details the message is not in the row


def test_a_text_query_keeps_the_type_counts_and_kpis_of_the_default_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # no BootUI test of the journal path; covers McpAgentViews.java:303-307 (the report's typeCounts and kpis are
    # returned unchanged); LiveActivityControllerTests.activityDelegatesEntriesAndPageInfoToStoreWhenPersistenceEnabled
    # holds the same for a store-served text query
    journal = _MemoSpyJournal()
    _offer(journal, _http("r-slow", path="/slow", routeTemplate="/slow", durationNanos=90_000_000, epochMillis=EPOCH))
    _offer(journal, _child("sql", "r-slow"))
    _offer(journal, *(_child("log", None, template=f"failed {i}", epochMillis=EPOCH + 10 + i) for i in range(4)))
    monkeypatch.setattr(activity_feed, "TEXT_WINDOW_EVENTS", 3)  # the ring is longer than the text window
    default = _feed(journal)
    journal.memos.clear()
    searched = render_feed(journal, SETTINGS, FeedFilter.of(text="failed"), window_warning=True)
    assert searched is not None
    assert len({id(memo) for memo in journal.memos}) == 1  # one read: the text and default windows share a memo
    # positive control: the rows still come from the text window only
    assert [row["summary"] for row in searched.entries] == ["failed 3", "failed 2", "failed 1"]
    assert searched.warnings == [_window_warning(3, 6)]
    assert default.type_counts == {"REQUEST": 1, "SQL": 1, "LOG": 4}
    assert default.kpis["slowestEndpoint"] == "/slow"
    assert searched.type_counts == default.type_counts
    assert searched.kpis == default.kpis


def test_a_text_query_does_not_search_the_correlation_id() -> None:
    journal = _journal()
    _offer(journal, _child("log", None, traceId="abc123trace", template="cache miss"))
    rows = _feed(journal).entries
    assert [row["correlationId"] for row in rows] == ["abc123trace"]  # positive control: the id is shown
    assert _ids(journal, text="abc123trace") == []
    assert _ids(journal, text="cache") == [f"{RUN}-0"]
