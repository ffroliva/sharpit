"""The journal-fed Live Activity feed: selection, panel gate, row ids, parents and the N+1 flag.

Port of BootUI ``JournalActivityFeed.render`` (``JournalActivityFeed.java:191-318``) and
``JournalActivityReports.report`` (``JournalActivityReports.java:90-99,141-147``) over a bounded window of the
journal (``RuntimeJournal.feed_window``). Masking first (D-shown): every decision reads the shown value; only the
selected events are masked whole. Under ``METADATA_ONLY`` the feed reads nothing (D-metadata).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.activity_decision import Decision, Memo, ShownValues, decide
from sharpit.engine.capture.activity_rows import RENDERERS, RowContext, readable, render, row_time
from sharpit.engine.capture.request_journal import AiCallOwners, panel_of

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import FeedEvent, RuntimeJournal
    from sharpit.settings import SharpitSettings

FEED_WINDOW_EVENTS = 2_000  # predicted until the Task 18 spike measures it (D-window)

Decided = tuple["FeedEvent", Decision]


def panel_gate(settings: SharpitSettings) -> Callable[[str], bool]:
    """Whether a panel is enabled; a panel id with no settings entry is disabled (fail closed)."""
    panels = settings.panels

    def enabled(panel: str) -> bool:
        entry = panels.get(panel)
        return entry is not None and entry.enabled

    return enabled


def _source_enabled(source: str, panel_enabled: Callable[[str], bool]) -> bool:
    """``JournalActivityReports.panelEnabled`` for the journal feed, fail closed: a source with no panel, or whose
    predicate raises, gives no rows."""
    panel = panel_of({"source": source})
    if panel is None:
        return False
    try:
        return bool(panel_enabled(panel))
    except Exception:  # noqa: BLE001 - a failing panel predicate hides its rows (JournalActivityReports.java:141-147)
        return False


class _Masked:
    """The whole masked events of one read, each masked once, on the read's shared memo."""

    def __init__(self, journal: RuntimeJournal, memo: Memo) -> None:
        self._journal = journal
        self._memo = memo
        self._done: dict[int, dict[str, object]] = {}

    def __call__(self, source: str, event: dict[str, object]) -> dict[str, object]:
        key = id(event)
        if key not in self._done:
            self._done[key] = self._journal.masked_events(source, (event,), self._memo)[0]
        return self._done[key]


def _row_id(journal: RuntimeJournal, feed: FeedEvent, decision: Decision) -> str:
    """A REQUEST row's id is its shown request id (the exchange's id); other rows ``<runId>-<sequence>``."""
    if decision.source == "http" and decision.request_id is not None:
        return decision.request_id
    return f"{journal.run_id}-{feed.sequence}"


def _requests(decided: list[Decided]) -> dict[str | None, Decided]:
    """The shown requests of the window by shown request id, each a row the feed renders; the newest wins, as
    BootUI's map filled oldest first (``JournalActivityFeed.java:209-213``)."""
    requests: dict[str | None, Decided] = {}
    for feed, decision in decided:  # newest first
        if decision.source == "http" and decision.request_id is not None and readable(decision, feed.stamp):
            requests.setdefault(decision.request_id, (feed, decision))
    return requests


def count_select(selects: dict[str, int], key: str) -> bool:
    """``JournalActivityFeed.countSelect``: count one SELECT key of a request; False when it replaced another."""
    del selects, key
    return False


def _joined(decision: Decision, stamp: int) -> dict[str, object]:
    """What ``AiCallOwners`` reads of an event, built from its decision only: the shown ids, the row time (the ring
    stamp for an AI call without an epoch) and the duration; never a raw event."""
    return {
        "source": decision.source,
        "requestId": decision.request_id,
        "traceId": decision.trace_id,
        "executionId": decision.execution_id,
        "epochMillis": row_time(decision, stamp),
        "durationNanos": decision.duration_nanos,
    }


def _owners(journal: RuntimeJournal, requests: Mapping[str | None, Decided]) -> AiCallOwners:
    """``AiCallOwners`` over the shown requests (``JournalActivityFeed.java:208-213``)."""
    owners = AiCallOwners(journal.evicted_request_of)
    for feed, decision in requests.values():
        owners.learn(_joined(decision, feed.stamp))
    return owners


def _parent(decision: Decision, stamp: int, owners: AiCallOwners, requests: Mapping[str | None, Decided]) -> str | None:
    """``JournalActivityFeed.parentOf``: the shown request id, else, for an AI call, the request ``AiCallOwners``
    attributes it to; only a request the feed shows. sharpit renders no execution rows, so an event of an execution
    has no parent."""
    if decision.source == "http":
        return None
    owner = owners.owner_of(_joined(decision, stamp))
    return owner if owner in requests else None


def feed_rows(
    journal: RuntimeJournal, settings: SharpitSettings, panel_enabled: Callable[[str], bool] | None = None
) -> list[dict[str, Any]] | None:
    """The rows of the journal window, newest first, of the sources whose panel is enabled; ``None`` under
    ``METADATA_ONLY`` (the caller serves the buffer feed, D-metadata)."""
    masker = journal.masker
    if masker.mask_text("") is None:  # METADATA_ONLY withholds every text: read nothing
        return None
    enabled = panel_enabled or panel_gate(settings)
    sources = frozenset(source for source in RENDERERS if _source_enabled(source, enabled))
    window = journal.feed_window(sources, FEED_WINDOW_EVENTS)
    memo: Memo = {}
    shown = ShownValues(journal.masked_events, memo, masker)
    decided: list[Decided] = [(feed, d) for feed in window.events if (d := decide(feed.event, shown)) is not None]
    requests = _requests(decided)
    owners = _owners(journal, requests)
    context = RowContext(
        stamp=0,
        masker=masker,
        request_slow_ms=settings.activity_request_slow_threshold_ms,
        sql_slow_ms=settings.sql_trace_slow_query_threshold_millis,
    )
    masked = _Masked(journal, memo)
    rows: list[dict[str, Any]] = []
    for feed, decision in decided:
        row = _rendered(feed, decision, replace(context, stamp=feed.stamp), requests, masked)
        if row is not None:
            row["id"] = _row_id(journal, feed, decision)
            row["parentId"] = _parent(decision, feed.stamp, owners, requests)
            rows.append(row)
    return rows


def _rendered(
    feed: FeedEvent,
    decision: Decision,
    context: RowContext,
    requests: Mapping[str | None, Decided],
    masked: _Masked,
) -> dict[str, Any] | None:
    """The row of one decided event; only an event that renders, and its EXCEPTION row's owner, is masked whole."""
    if not readable(decision, context.stamp):
        return None
    if decision.source == "exception" and (owner := requests.get(decision.request_id)) is not None:
        context = replace(context, owner=masked("http", owner[0].event))
    return render(decision, masked(decision.source, feed.event), context)
