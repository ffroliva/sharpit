"""The journal-fed Live Activity feed: exposure gate, selection, panel gate, row ids (scenarios S2, S4, S6, S7, S9,
S11b, S34).

Port of BootUI ``JournalActivityReports.report`` and ``JournalActivityFeed.render`` over the journal's bounded window.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import time
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from sharpit.engine.capture import activity_feed
from sharpit.engine.capture.activity_feed import feed_rows, panel_gate
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import exchange_row, http_event
from sharpit.engine.capture.journal import FeedWindow, RuntimeJournal
from sharpit.engine.capture.request_journal import AiCallOwners, panel_of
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
    _OwnersSpy.seen = []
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


# Task 11 removes these marks; applied after the definitions so each test's source is unchanged when they go
_TASK_11 = pytest.mark.xfail(strict=True, reason="Task 11")
test_a_request_repeating_one_select_at_the_threshold_is_flagged_as_an_n_plus_one = _TASK_11(
    test_a_request_repeating_one_select_at_the_threshold_is_flagged_as_an_n_plus_one
)
test_the_n_plus_one_key_derives_from_the_shown_sql = _TASK_11(test_the_n_plus_one_key_derives_from_the_shown_sql)
test_the_n_plus_one_statements_are_masked_once_per_distinct_raw_statement = _TASK_11(
    test_the_n_plus_one_statements_are_masked_once_per_distinct_raw_statement
)
test_a_statement_that_was_not_executed_is_not_counted = _TASK_11(test_a_statement_that_was_not_executed_is_not_counted)
test_a_long_key_is_hashed_and_sixteen_keys_are_kept_per_request = _TASK_11(
    test_a_long_key_is_hashed_and_sixteen_keys_are_kept_per_request
)
test_window_cut_undercounts_n_plus_one_for_a_cut_request = _TASK_11(
    test_window_cut_undercounts_n_plus_one_for_a_cut_request
)
