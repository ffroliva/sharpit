"""Runtime Insights window completeness fields and exercised owner digests (BootUI 2.8.0)."""

from __future__ import annotations

import hashlib
from typing import Any

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.tools import COMMANDS
from sharpit.settings_registry import JOURNAL_SOURCES

STEPS = Steps(COMMANDS)


def _sha256(prefix: str, owner: str) -> str:
    return hashlib.sha256(f"{prefix}{owner}".encode()).hexdigest()


def _http(request_id: str, route: str, *, epoch_ms: int = 1_700_000_000_000) -> dict[str, Any]:
    method, _, path = route.partition(" ")
    return {
        "source": "http",
        "requestId": request_id,
        "route": route,
        "routeTemplate": path or route,
        "method": method,
        "path": path or route,
        "status": 200,
        "durationNanos": 1_000_000,
        "epochMillis": epoch_ms,
        "startNanos": 1_000,
    }


def _tx(
    request_id: str,
    method: str,
    *,
    begun: bool = True,
    boundary_known: bool = True,
    savepoint: bool = False,
    nested: bool = False,
    read_only: bool = True,
    orm_statements: int = -1,
    orm_flushes: int = -1,
    orm_dirty_entities: int = -1,
) -> dict[str, Any]:
    return {
        "source": "transaction",
        "requestId": request_id,
        "method": method,
        "begun": begun,
        "boundaryKnown": boundary_known,
        "savepoint": savepoint,
        "nested": nested,
        "readOnly": read_only,
        "ormStatements": orm_statements,
        "ormFlushes": orm_flushes,
        "ormDirtyEntities": orm_dirty_entities,
        "epochMillis": 1_700_000_000_000,
        "durationNanos": 100_000,
        "startNanos": 1_100,
    }


def test_window_emits_clears_interrupted_and_unsampled_defaults_on_clean_journal() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    window = InsightsService(journal).report()["window"]
    assert window.get("recordingClears") == 0
    assert window.get("captureInterrupted") is False
    assert window.get("unsampledRequests") == 0


# ported: RuntimeInsightsServiceTests.clearingTheRecordingInvalidatesTheCachedReportEvenWithoutAnyNewEvent
def test_clearing_the_recording_increments_recording_clears_and_marks_window_incomplete() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    service = InsightsService(journal)
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is True

    journal.discard()
    after_clear = service.report()
    assert after_clear["window"].get("recordingClears") == 1
    assert after_clear["window"].get("captureInterrupted") is True
    assert agent_list(after_clear, None, None, STEPS).get("completeWindow") is False

    journal.offer(_http("r2", "GET /api/clean", epoch_ms=1_700_000_100_000))
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is False


def test_clearing_an_empty_journal_increments_clears_without_interrupting_but_window_is_incomplete() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.discard()
    report = InsightsService(journal).report()
    assert report["window"].get("recordingClears") == 1
    assert report["window"].get("captureInterrupted") is False
    assert agent_list(report, None, None, STEPS).get("completeWindow") is False


def test_clearing_only_unlinked_events_marks_capture_interrupted() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer({"source": "log", "epochMillis": 1_000, "traceId": None, "level": "INFO", "template": "hello"})
    journal.discard()
    report = InsightsService(journal).report()
    assert report["window"].get("recordingClears") == 1
    assert report["window"].get("captureInterrupted") is True
    assert agent_list(report, None, None, STEPS).get("completeWindow") is False


# ported: RuntimeInsightsServiceTests.evictingAllViolatingRequestsDoesNotRestoreACompleteWindow
def test_evicting_events_marks_capture_interrupted_and_window_incomplete() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=2)
    journal.offer(_http("r1", "GET /api/old", epoch_ms=1_000))
    journal.offer(_http("r2", "GET /api/mid", epoch_ms=2_000))
    service = InsightsService(journal)
    assert service.report()["window"].get("captureInterrupted") is False
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is True

    journal.offer(_http("r3", "GET /api/new", epoch_ms=3_000))
    report = service.report()
    assert report["window"]["evictedEvents"] == 1
    assert report["window"].get("captureInterrupted") is True
    assert agent_list(report, None, None, STEPS).get("completeWindow") is False


# ported: RuntimeInsightsServiceTests.aRecordingPauseStaysIncompleteAfterResumeEvenWithoutNewEvents
def test_a_recording_pause_stays_incomplete_after_resume_even_without_new_events() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    service = InsightsService(journal)
    assert service.report()["window"].get("captureInterrupted") is False
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is True

    journal.suspend()
    assert service.report()["window"].get("captureInterrupted") is True
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is False

    journal.resume()
    assert service.report()["window"].get("captureInterrupted") is True
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is False

    journal.offer(_http("r1", "GET /api/clean"))
    assert service.report()["window"].get("captureInterrupted") is True
    assert agent_list(service.report(), None, None, STEPS).get("completeWindow") is False


def test_dropped_events_mark_capture_interrupted() -> None:
    journal = RuntimeJournal(sources=["http"], max_bytes=1)
    journal.offer(_http("r1", "GET /api/big"))
    report = InsightsService(journal).report()
    assert report["window"]["droppedEvents"] == 1
    assert report["window"].get("captureInterrupted") is True
    assert agent_list(report, None, None, STEPS).get("completeWindow") is False


def test_exercised_owner_counts_digests_http_routes_and_qualifying_transactions() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    journal.offer(_http("r2", "GET /api/orders"))
    journal.offer(_http("r3", "POST /api/orders"))
    journal.offer(_http("r4", "   "))  # blank route ignored
    # Qualifying independent non-nested transactions
    journal.offer(_tx("r1", "app.orders.load_order", read_only=True))
    journal.offer(_tx("r2", "app.orders.load_order", read_only=False, orm_statements=2))
    journal.offer(_tx("r3", "app.orders.flush_order", read_only=False, orm_flushes=1))
    journal.offer(_tx("r3", "app.orders.dirty_order", read_only=False, orm_dirty_entities=3))
    # Non-qualifying transactions (must not be counted)
    journal.offer(_tx("r1", "app.orders.savepoint_tx", savepoint=True, read_only=True))
    journal.offer(_tx("r1", "app.orders.nested_tx", nested=True, read_only=True))
    journal.offer(_tx("r1", "app.orders.unbegun_tx", begun=False, read_only=True))
    journal.offer(_tx("r1", "app.orders.unknown_boundary", boundary_known=False, read_only=True))
    journal.offer(_tx("r1", "app.orders.no_orm_rw", read_only=False))
    journal.offer(_tx("r1", "unknown", read_only=True))
    journal.offer(_tx("r1", "   ", read_only=True))

    report = InsightsService(journal).report()
    expected = {
        _sha256("owner:", "GET /api/orders"): 2,
        _sha256("owner:", "POST /api/orders"): 1,
        _sha256("owner:", "app.orders.load_order"): 2,
        _sha256("owner:", "app.orders.flush_order"): 1,
        _sha256("owner:", "app.orders.dirty_order"): 1,
    }
    assert report.get("exercisedOwnerCounts") == expected
    assert list(report["exercisedOwnerCounts"]) == sorted(expected)


def test_exercised_owner_counts_respects_panel_visibility() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    journal.offer(_tx("r1", "app.orders.load_order", read_only=True))

    no_http = InsightsService(journal, panel_enabled=lambda p: p != "http-exchanges").report()
    assert no_http.get("exercisedOwnerCounts") == {}

    no_tx = InsightsService(journal, panel_enabled=lambda p: p != "transactions").report()
    assert no_tx.get("exercisedOwnerCounts") == {_sha256("owner:", "GET /api/orders"): 1}


def test_exercised_owner_counts_keeps_1024_and_fails_closed_to_empty_on_1025() -> None:
    journal_ok = RuntimeJournal(sources=JOURNAL_SOURCES)
    for i in range(1024):
        journal_ok.offer(_http(f"r{i}", f"GET /api/r/{i}"))
    ok_counts = InsightsService(journal_ok).report().get("exercisedOwnerCounts")
    assert isinstance(ok_counts, dict)
    assert len(ok_counts) == 1024

    # Adding a duplicate route does not overflow
    journal_ok.offer(_http("r-dup", "GET /api/r/0"))
    dup_counts = InsightsService(journal_ok).report().get("exercisedOwnerCounts")
    assert isinstance(dup_counts, dict)
    assert len(dup_counts) == 1024
    assert dup_counts[_sha256("owner:", "GET /api/r/0")] == 2

    # 1025th distinct route overflows and fails closed to empty map
    journal_ok.offer(_http("r1024", "GET /api/r/1024"))
    assert InsightsService(journal_ok).report().get("exercisedOwnerCounts") == {}


def test_exercised_owner_counts_overflow_via_transaction_owner_fails_closed() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    for i in range(1024):
        journal.offer(_http(f"r{i}", f"GET /api/r/{i}"))
    journal.offer(_tx("r0", "app.extra.tx_owner", read_only=True))
    assert InsightsService(journal).report().get("exercisedOwnerCounts") == {}


def test_exercised_owner_counts_masks_secrets_before_digesting_and_withholds_at_metadata_only() -> None:
    # Under MASKED exposure, secrets in route/method are masked BEFORE SHA-256 hashing
    masked_journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.MASKED, True))
    masked_journal.offer(_http("r1", "GET /api/items?token=hunter2hunter2"))
    masked_journal.offer(_http("r2", "GET /api/items?token=anothersecret99"))
    masked_journal.offer(_http("r3", "GET /api/items/token=hunter2hunter2"))
    masked_journal.offer(_tx("r1", "app.svc.call(password=hunter2hunter2)", read_only=True))
    counts = InsightsService(masked_journal).report().get("exercisedOwnerCounts")
    assert isinstance(counts, dict)
    assert _sha256("owner:", "GET /api/items?token=hunter2hunter2") not in counts
    assert _sha256("owner:", "GET /api/items/token=hunter2hunter2") not in counts
    assert _sha256("owner:", "app.svc.call(password=hunter2hunter2)") not in counts
    # Query-string credentials mask the whole route label to "******"; pair text masks the secret value
    assert counts.get(_sha256("owner:", "******")) == 2
    assert counts.get(_sha256("owner:", "GET /api/items/token=******")) == 1
    assert counts.get(_sha256("owner:", "app.svc.call(password=******")) == 1

    # Under METADATA_ONLY exposure, no route or method digest is emitted
    meta_journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.METADATA_ONLY, True))
    meta_journal.offer(_http("r1", "GET /api/orders"))
    meta_journal.offer(_tx("r1", "app.orders.load_order", read_only=True))
    assert InsightsService(meta_journal).report().get("exercisedOwnerCounts") == {}


def test_unavailable_report_emits_empty_exercised_owner_counts() -> None:
    report = InsightsService(None).report()
    assert report["available"] is False
    assert report.get("exercisedOwnerCounts") == {}
