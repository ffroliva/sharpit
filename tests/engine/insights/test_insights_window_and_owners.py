"""Runtime Insights window completeness fields and exercised owner digests (BootUI 2.8.0)."""

from __future__ import annotations

import gc
import hashlib
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture import transaction_journal
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.route_totals import MAX_ROUTES
from sharpit.engine.collectors.insights import service as service_module
from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.service import InsightsService, insights_service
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


def _tx(request_id: str, method: str) -> dict[str, Any]:
    """A committed, independent transaction as the capture records it: the production event builder."""
    return transaction_journal.event_packet(
        epoch_millis=1_700_000_000_000,
        duration_nanos=100_000,
        trace_id=None,
        request_id=request_id,
        thread="MainThread",
        end_thread="MainThread",
        failed_or_slow=False,
        method=method,
        rolled_back=False,
        nested=False,
        savepoint=False,
        start_nanos=1_100,
        fail_cls=None,
        begun=True,
        boundary_known=True,
    )[0]


@pytest.fixture
def handles() -> Iterator[list[Any]]:
    installed: list[Any] = []
    yield installed
    for handle in installed:
        handle.uninstall_capture()


def _installed(handles: list[Any], app: FastAPI, **options: Any) -> Any:
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, **options)
    handles.append(handle)
    return handle


def _app() -> FastAPI:
    app = FastAPI()
    app.add_api_route("/orders", lambda: {"ok": True})
    return app


def _complete(report: dict[str, Any]) -> object:
    return agent_list(report, None, None, STEPS)["completeWindow"]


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


def test_a_disabled_source_is_refused_without_marking_the_window_incomplete(handles: list[Any]) -> None:
    # derived: BootUI v2.8.0 RuntimeJournal.offer returns before counting when settings.records(source) is false
    gc.collect()  # a failed task that an earlier test left behind is logged when it is collected: not during this test
    app = _app()
    handle = _installed(handles, app, runtime_journal_sources=("http",))
    with TestClient(app) as client:
        client.get("/orders")
        logging.getLogger("app.orders").warning("stock is low")
        report = insights_service(handle.context).report()
    assert handle.context.capture.journal.status()["dropped"] == {"log": 1}  # the record did reach the journal
    assert report["window"]["requests"] == 1
    assert report["window"]["droppedEvents"] == 0
    assert report["window"]["captureInterrupted"] is False
    assert _complete(report) is True


@pytest.mark.parametrize("key", ["http", "failed", "reentrant", "mail-trap"])
def test_a_drop_of_an_enabled_or_unknown_source_still_marks_the_window_incomplete(key: str) -> None:
    journal = RuntimeJournal(sources=["http"])
    journal.count_dropped(key)
    report = InsightsService(journal).report()
    assert report["window"]["droppedEvents"] == 1
    assert _complete(report) is False


def test_uninstalling_capture_marks_the_window_incomplete(handles: list[Any]) -> None:
    app = _app()
    handle = _installed(handles, app)
    client = TestClient(app)
    client.get("/orders")
    assert _complete(insights_service(handle.context).report()) is True

    handle.uninstall_capture()
    client.get("/orders")
    report = insights_service(handle.context).report()
    assert report["window"]["requests"] == 1  # the second request went unrecorded
    assert report["window"]["captureInterrupted"] is True
    assert _complete(report) is False


def test_a_window_whose_http_capture_was_refused_is_incomplete(handles: list[Any]) -> None:
    app = _app()
    client = TestClient(app)
    client.get("/orders")  # builds the middleware stack: the install below is too late
    handle = _installed(handles, app)
    client.get("/orders")
    report = insights_service(handle.context).report()
    assert report["window"]["requests"] == 0
    assert report["window"]["captureInterrupted"] is True
    assert _complete(report) is False


def test_a_window_without_a_request_capture_panel_is_incomplete(handles: list[Any]) -> None:
    app = _app()
    panels = ("http-exchanges", "exceptions", "sql-trace", "activity", "security-logs")
    handle = _installed(handles, app, panels={panel: {"enabled": False} for panel in panels})
    TestClient(app).get("/orders")
    report = insights_service(handle.context).report()
    assert report["window"]["captureInterrupted"] is True
    assert _complete(report) is False


def test_exercised_owner_counts_digests_http_routes() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    journal.offer(_http("r2", "GET /api/orders"))
    journal.offer(_http("r3", "POST /api/orders"))
    journal.offer(_http("r4", "   "))  # blank route ignored
    expected = {
        _sha256("owner:", "GET /api/orders"): 2,
        _sha256("owner:", "POST /api/orders"): 1,
    }
    counts = InsightsService(journal).report()["exercisedOwnerCounts"]
    assert counts == expected
    assert list(counts) == sorted(expected)


def test_a_recorded_transaction_names_no_exercised_owner() -> None:
    # BootUI counts a transaction that is read-only or did ORM work; the capture records neither fact
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    journal.offer(_tx("r1", "app/orders.py:12 load_order"))
    report = InsightsService(journal).report()
    assert [row["byRequestId"] for row in report["coverage"] if row["source"] == "transaction"] == [1]
    assert report["exercisedOwnerCounts"] == {_sha256("owner:", "GET /api/orders"): 1}


def _digested(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The owners digested from now on, in order."""
    digested: list[str] = []
    real = service_module.owner_digest
    monkeypatch.setattr(service_module, "owner_digest", lambda owner: digested.append(owner) or real(owner))
    return digested


def test_exercised_owners_are_digested_once_per_route(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    for i in range(6):
        journal.offer(_http(f"r{i}", f"GET /api/{i % 2}"))
    digested = _digested(monkeypatch)
    counts = InsightsService(journal).report()["exercisedOwnerCounts"]
    assert counts == {_sha256("owner:", "GET /api/0"): 3, _sha256("owner:", "GET /api/1"): 3}
    assert sorted(digested) == ["GET /api/0", "GET /api/1"]


def test_one_insight_digests_no_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))
    digested = _digested(monkeypatch)
    InsightsService(journal).insight("latency:none")
    assert digested == []


class _CountedOnly(RequestSampler):
    """Records no request in full."""

    def __init__(self) -> None:
        super().__init__(SamplingSettings())

    def sample(self, method: str, path: str) -> bool:
        return False


def _counted(journal: RuntimeJournal, route: str, times: int = 1) -> None:
    for _ in range(times):
        journal.count_unsampled("GET", route, 200, 1_000, 1_700_000_000_000)


def test_exercised_owner_counts_cover_evicted_and_only_counted_requests() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=1, sampler=_CountedOnly())
    for i in range(3):
        journal.offer(_http(f"r{i}", "GET /api/orders"))
    _counted(journal, "/api/items", 2)
    assert InsightsService(journal).report()["exercisedOwnerCounts"] == {
        _sha256("owner:", "GET /api/orders"): 3,
        _sha256("owner:", "GET /api/items"): 2,
    }


def test_an_evicted_route_whose_label_is_masked_still_counts() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=1, masker=Masker(Exposure.MASKED, True))
    journal.offer(_http("r1", "GET /hooks/" + "AKIA" + "IOSFODNN7EXAMPLE"))
    journal.offer(_http("r2", "GET /hooks/" + "AKIA" + "I44QH8DHBEXAMPLE"))
    assert InsightsService(journal).report()["exercisedOwnerCounts"] == {_sha256("owner:", "******"): 2}


@pytest.mark.parametrize("max_events", [10, 2], ids=["stored", "evicted"])
def test_a_redirect_labelled_like_a_route_never_changes_the_count_of_the_route(max_events: int) -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=max_events)
    journal.offer({**_http("r1", "GET /a"), "routeTemplate": None, "path": "/a/", "status": 307})
    journal.offer(_http("r2", "GET /a"))
    journal.offer(_http("r3", "GET /b"))
    assert InsightsService(journal).report()["exercisedOwnerCounts"] == {
        _sha256("owner:", "GET /a"): 1,
        _sha256("owner:", "GET /b"): 1,
    }


def test_a_request_without_a_matched_route_counts_only_while_its_event_is_stored() -> None:
    def counts(max_events: int) -> dict[str, int]:
        journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=max_events)
        journal.offer({**_http("r1", "GET /a"), "routeTemplate": None, "path": "/a/", "status": 307})
        journal.offer(_http("r2", "GET /b"))
        return InsightsService(journal).report()["exercisedOwnerCounts"]

    assert counts(max_events=10) == {_sha256("owner:", "GET /a"): 1, _sha256("owner:", "GET /b"): 1}
    assert counts(max_events=1) == {_sha256("owner:", "GET /b"): 1}


def test_a_route_only_a_request_that_crossed_a_clear_asked_for_has_no_count() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    journal.discard()
    _counted(journal, "/api/orders")  # it began before the clear
    assert [row.requests for row in journal.route_totals().routes] == [0]
    assert InsightsService(journal).report()["exercisedOwnerCounts"] == {}


def test_an_evicted_route_that_counts_as_exercised_keeps_the_window_incomplete() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=1)
    journal.offer(_http("r1", "GET /api/old"))
    journal.offer(_http("r2", "GET /api/new"))
    listed = agent_list(InsightsService(journal).report(), "all", None, STEPS)
    assert listed["exercisedOwnerCounts"].get(_sha256("owner:", "GET /api/old")) == 1
    assert listed["completeWindow"] is False


def test_a_finding_names_only_requests_the_journal_still_holds() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, max_events=20)
    for i in range(40):
        event = _http(f"r{i}", "GET /api/slow", epoch_ms=1_700_000_000_000 + i * 10_000)
        journal.offer({**event, "durationNanos": 3_000_000_000})
    report = InsightsService(journal).report()
    held = {r["requestId"] for r in journal.records("http")}
    named = {i for o in report["observations"] for i in o["exemplarRequestIds"]}
    assert report["exercisedOwnerCounts"] == {_sha256("owner:", "GET /api/slow"): 40}
    assert named
    assert named <= held


def test_a_window_says_how_many_requests_were_not_selected() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    journal.offer(_http("r1", "GET /api/orders"))
    _counted(journal, "/api/orders", 2)
    report = InsightsService(journal).report()
    assert report["window"]["unsampledRequests"] == 2
    assert (
        "Request sampling did not select 2 of 3 requests: one that failed, was slow or was cancelled, "
        "or that has a recorded failed or slow statement, transaction, connection or AI call, a started process or a "
        "security finding, keeps its event and is in `requests`, any other only counts for its route, so the "
        "observations may lack their evidence."
    ) in report["limitations"]
    assert _complete(report) is False


def test_a_stored_failure_that_was_not_selected_does_not_read_as_an_unrecorded_request() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    journal.offer({**_http("r1", "GET /api/orders"), "status": 500, "childrenSampled": False})
    report = InsightsService(journal).report()
    assert (report["window"]["requests"], report["window"]["unsampledRequests"]) == (1, 1)
    assert (
        "Request sampling did not select 1 of 1 request: one that failed, was slow or was cancelled, "
        "or that has a recorded failed or slow statement, transaction, connection or AI call, a started process or a "
        "security finding, keeps its event and is in `requests`, any other only counts for its route, so the "
        "observations may lack their evidence."
    ) in report["limitations"]


UNKNOWN_UNSAMPLED = (
    "How many requests the request sampling did not select is not known: the observations may lack the "
    "evidence of some."
)


def _overflowed(sampler: RequestSampler | None) -> RuntimeJournal:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=sampler)
    for i in range(MAX_ROUTES + 1):
        journal.offer(_http(f"r{i}", f"GET /api/r/{i}"))
    return journal


def test_the_number_of_unsampled_requests_is_unknown_when_routes_were_not_counted() -> None:
    report = InsightsService(_overflowed(_CountedOnly())).report()
    assert report["window"]["unsampledRequests"] is None
    assert UNKNOWN_UNSAMPLED in report["limitations"]
    assert _complete(report) is False


def test_without_a_sampler_no_request_is_unsampled_however_many_routes_there_are() -> None:
    report = InsightsService(_overflowed(None)).report()
    assert report["window"]["unsampledRequests"] == 0
    assert UNKNOWN_UNSAMPLED not in report["limitations"]


def test_a_hidden_http_panel_shows_no_count_of_the_run() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    _counted(journal, "/api/orders", 2)
    report = InsightsService(journal, panel_enabled=lambda p: p != "http-exchanges").report()
    assert report["window"]["unsampledRequests"] is None
    assert report["exercisedOwnerCounts"] == {}


def test_a_clear_after_the_events_were_read_keeps_the_number_of_unsampled_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    _counted(journal, "/api/orders", 2)
    read = journal.view

    def cleared_after(*args: Any, **kwargs: Any) -> Any:
        answer = read(*args, **kwargs)
        journal.discard()
        return answer

    monkeypatch.setattr(journal, "view", cleared_after)
    assert InsightsService(journal).report()["window"]["unsampledRequests"] == 2


def test_zero_recorded_requests_do_not_read_as_an_idle_run_when_some_were_only_counted() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES, sampler=_CountedOnly())
    _counted(journal, "/api/orders", 2)
    listed = agent_list(InsightsService(journal).report(), None, None, STEPS)
    assert listed["requests"] == 0
    assert listed["limitations"][0] == (
        "requests counts recorded HTTP exchanges only, and request sampling was on, so requests 0 is not proof the "
        "run was idle."
    )


def test_exercised_owner_counts_respects_panel_visibility() -> None:
    journal = RuntimeJournal(sources=JOURNAL_SOURCES)
    journal.offer(_http("r1", "GET /api/orders"))

    no_http = InsightsService(journal, panel_enabled=lambda p: p != "http-exchanges").report()
    assert no_http.get("exercisedOwnerCounts") == {}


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


def test_exercised_owner_counts_masks_secrets_before_digesting_and_withholds_at_metadata_only() -> None:
    # Under MASKED exposure, secrets in a route are masked BEFORE SHA-256 hashing
    masked_journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.MASKED, True))
    masked_journal.offer(_http("r1", "GET /api/items?token=hunter2hunter2"))
    masked_journal.offer(_http("r2", "GET /api/items?token=anothersecret99"))
    masked_journal.offer(_http("r3", "GET /api/items/token=hunter2hunter2"))
    counts = InsightsService(masked_journal).report().get("exercisedOwnerCounts")
    assert isinstance(counts, dict)
    assert _sha256("owner:", "GET /api/items?token=hunter2hunter2") not in counts
    assert _sha256("owner:", "GET /api/items/token=hunter2hunter2") not in counts
    # Query-string credentials mask the whole route label to "******"; pair text masks the secret value
    assert counts.get(_sha256("owner:", "******")) == 2
    assert counts.get(_sha256("owner:", "GET /api/items/token=******")) == 1

    # Under METADATA_ONLY exposure, no route digest is emitted
    meta_journal = RuntimeJournal(sources=JOURNAL_SOURCES, masker=Masker(Exposure.METADATA_ONLY, True))
    meta_journal.offer(_http("r1", "GET /api/orders"))
    assert InsightsService(meta_journal).report().get("exercisedOwnerCounts") == {}


def test_unavailable_report_emits_empty_exercised_owner_counts() -> None:
    report = InsightsService(None).report()
    assert report["available"] is False
    assert report.get("exercisedOwnerCounts") == {}
