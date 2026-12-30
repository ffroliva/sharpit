"""Profile resources (BootUI ``ResourceProfileService``): what reads and stops leave alone, and the baseline that a
finished session is compared with. The readings are canned; ``test_resource_profile.py`` has the real ones."""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights import profile
from sharpit.engine.collectors.insights.profile import RESOURCES_OFF, BaselineRefused, ResourceProfile
from sharpit.engine.collectors.insights.resource_profile import comparison, report
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.resource_profile.sampler import StackSampler
from sharpit.engine.collectors.insights.service import DISABLED
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

KEYS = [
    "state", "reason", "sampler", "startedAt", "endsAt", "finishedAt", "maxDurationSeconds", "cpuSamples",
    "outsideSamples", "requests", "virtualThreadPinningSupported", "pinnedEvents", "outsidePinnedEvents",
    "pinnedDurationMicros", "routes", "routesOmitted", "limitations",
    "baselinePinned", "baselineStartedAt", "baselineFinishedAt", "comparison",
]  # fmt: skip


# ported: ResourceProfileServiceTests.withoutTheResourcesSourceOrTheJournalNoSessionStarts
def test_without_the_resources_source_or_the_journal_no_session_starts() -> None:
    without = RuntimeJournal(sources=("http", "sql"))
    refused = ResourceProfile(without, 5).start()
    assert refused["state"] == "UNAVAILABLE"
    assert refused["reason"] == RESOURCES_OFF
    disabled = ResourceProfile(None, 5).status()
    assert disabled["state"] == "UNAVAILABLE"
    assert disabled["reason"] == DISABLED


def test_the_off_reason_names_the_sharpit_setting() -> None:
    assert RESOURCES_OFF == (
        "Profile resources joins samples to the request segments the runtime journal's resources source measures: "
        "add resources to SHARPIT_RUNTIME_JOURNAL_SOURCES."
    )


@pytest.mark.parametrize("call", ["status", "stop"])
def test_status_and_stop_start_nothing(call: str) -> None:
    threads = threading.active_count()
    service = ResourceProfile(RuntimeJournal(sources=JOURNAL_SOURCES), 45.0, sampler=StackSampler())
    shown = getattr(service, call)()
    assert list(shown) == KEYS
    assert shown["state"] == "IDLE"
    assert shown["reason"] is None
    assert shown["maxDurationSeconds"] == 45
    assert shown["virtualThreadPinningSupported"] is False
    assert shown["pinnedEvents"] is None
    assert shown["outsidePinnedEvents"] is None
    assert shown["pinnedDurationMicros"] is None
    assert (shown["cpuSamples"], shown["outsideSamples"], shown["requests"]) == (0, 0, 0)
    assert (shown["routes"], shown["routesOmitted"], shown["limitations"]) == ([], 0, [])
    assert shown["baselinePinned"] is False
    assert [shown[key] for key in ("baselineStartedAt", "baselineFinishedAt", "comparison")] == [None, None, None]
    assert threading.active_count() == threads


# ---- the baseline --------------------------------------------------------------------------------------------------

BASELINE = ("baselinePinned", "baselineStartedAt", "baselineFinishedAt")


@pytest.fixture
def own() -> Iterator[StackSampler]:
    one = StackSampler(period=0.001)
    yield one
    one.stop()


def _service(own: StackSampler, *, context_id: str = "ctx", **options: Any) -> ResourceProfile:
    options.setdefault("journal", RuntimeJournal(sources=JOURNAL_SOURCES))
    return ResourceProfile(options.pop("journal"), 60, context_id=context_id, sampler=own, **options)


def _run(service: ResourceProfile, monkeypatch: pytest.MonkeyPatch, work: dict[str, tuple[str, int]]) -> Any:
    """One finished session: per route the function that ran and its number of samples."""
    filled = threading.Event()
    for route in work:
        service.journal.offer(
            {"source": "http", "requestId": route, "route": route, "method": "GET", "status": 200, "durationNanos": 1}
        )

    def tick(samples: StackSamples) -> None:
        if not filled.is_set():
            for route, (function, count) in work.items():
                for _ in range(count):
                    samples.add(route, ("app.orders", function, 7, "orders.py"))
            filled.set()

    monkeypatch.setattr(StackSamples, "tick", tick)
    assert service.start()["state"] == "RUNNING"
    assert filled.wait(10)
    return service.stop()


def _compared(shown: dict[str, Any]) -> dict[str, Any]:
    assert shown["comparison"] is not None, "the session is compared with nothing"
    return shown["comparison"]


def _start_idle(service: ResourceProfile, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(StackSamples, "tick", lambda _samples: None)
    return service.start()


def test_without_a_pin_a_session_is_compared_with_the_previous_one(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    first = _run(service, monkeypatch, {"GET /a": ("load", 4)})
    assert [first[key] for key in (*BASELINE, "comparison")] == [False, None, None, None]
    second = _run(service, monkeypatch, {"GET /a": ("load", 4), "GET /b": ("save", 6)})
    assert [second[key] for key in BASELINE] == [False, first["startedAt"], first["finishedAt"]]
    assert _compared(second)["baselineSource"] == "PREVIOUS_RECORDING"
    assert _compared(second)["deltaCpuSamples"] == 6
    assert {row["route"]: row["status"] for row in _compared(second)["routes"]}["GET /b"] == "NEW"


# ported: AbstractCliConformanceTest.testCliResourceProfileLifecycleAndBaselineComparison
def test_a_pinned_baseline_survives_new_sessions_until_it_is_cleared(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    first = _run(service, monkeypatch, {"GET /a": ("load", 1)})
    times = [first["startedAt"], first["finishedAt"]]
    pinned = service.pin_baseline()
    assert [pinned[key] for key in BASELINE] == [True, *times]
    assert pinned["comparison"] is None  # a session is not compared with itself
    for count in (3, 5):
        later = _run(service, monkeypatch, {"GET /a": ("load", count)})
        assert [later[key] for key in BASELINE] == [True, *times]
        assert _compared(later)["baselineSource"] == "PINNED"
        assert _compared(later)["deltaCpuSamples"] == count - 1
    # BootUI's clear drops the baseline whole: the session before does not take its place
    cleared = service.clear_baseline()
    assert [cleared[key] for key in (*BASELINE, "comparison")] == [False, None, None, None]
    assert service.clear_baseline() == cleared
    after = _run(service, monkeypatch, {"GET /a": ("load", 7)})
    assert _compared(after)["baselineSource"] == "PREVIOUS_RECORDING"
    assert _compared(after)["deltaCpuSamples"] == 2


def _refusal(action: Callable[[], object]) -> str:
    try:
        action()
    except BaselineRefused as refused:
        return str(refused)
    return "not refused"


def test_a_pin_without_a_finished_session_is_refused(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(own)
    assert _refusal(service.pin_baseline) == comparison.PIN_WITHOUT_SESSION_REASON
    _start_idle(service, monkeypatch)
    assert _refusal(service.pin_baseline) == comparison.PIN_WITHOUT_SESSION_REASON
    assert _refusal(service.clear_baseline) == "not refused"


@pytest.mark.parametrize("action", ["pin_baseline", "clear_baseline"])
def test_both_baseline_actions_are_refused_while_the_profile_is_unavailable(own: StackSampler, action: str) -> None:
    off = _service(own, journal=RuntimeJournal(sources=("http", "sql")))
    assert _refusal(getattr(off, action)) == RESOURCES_OFF
    assert _refusal(getattr(_service(own, journal=None), action)) == DISABLED


def test_a_baseline_belongs_to_one_application(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    service, other = _service(own), _service(own, context_id="another")
    _run(service, monkeypatch, {"GET /a": ("load", 1)})
    service.pin_baseline()
    assert _refusal(other.pin_baseline) == comparison.PIN_WITHOUT_SESSION_REASON
    other.clear_baseline()
    running = _start_idle(service, monkeypatch)
    assert (running["state"], running["baselinePinned"]) == ("RUNNING", True)
    seen = other.status()
    assert [seen[key] for key in ("state", *BASELINE)] == ["RUNNING", False, None, None]


def test_every_state_names_the_retained_baseline_and_only_a_finished_one_compares(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    first = _run(service, monkeypatch, {"GET /a": ("load", 1)})
    service.pin_baseline()
    expected = [True, first["startedAt"], first["finishedAt"], None]
    running = _start_idle(service, monkeypatch)
    assert (running["state"], [running[key] for key in (*BASELINE, "comparison")]) == ("RUNNING", expected)
    service.stop()

    def broken(_samples: StackSamples) -> None:
        raise ValueError("a value of the host")

    monkeypatch.setattr(StackSamples, "tick", broken)
    service.start()
    if (run := own._run) is not None:
        run.thread.join(10)
    failed = service.status()
    assert (failed["state"], [failed[key] for key in (*BASELINE, "comparison")]) == ("FAILED", expected)
    service.journal.sources = ("http",)
    gone = service.status()
    assert (gone["state"], [gone[key] for key in (*BASELINE, "comparison")]) == (
        "UNAVAILABLE",
        [False, None, None, None],
    )


def test_two_reads_give_equal_notes_and_leave_the_stored_reports_alone(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    _run(service, monkeypatch, {"GET /a": ("load", 1)})
    service.pin_baseline()
    _run(service, monkeypatch, {"GET /a": ("load", 3)})
    latest, baseline = copy.deepcopy((service.latest, service.baseline))
    once = service.status()
    assert once["limitations"].count(comparison.IN_MEMORY_BASELINE_LIMITATION) == 1
    kept = copy.deepcopy(once)
    _compared(once)["routes"].clear()
    once["limitations"].append("a note of the reader")
    assert service.status() == kept
    assert service.latest == latest
    assert service.baseline == baseline


def test_the_comparison_reads_whole_reports_and_not_the_twenty_listed_routes(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    many = {f"GET /r{number:02}": ("load", 40 - number) for number in range(25)}
    _run(service, monkeypatch, many)
    second = _run(service, monkeypatch, {**many, "GET /r24": ("load", 60)})
    assert (len(second["routes"]), second["routesOmitted"]) == (20, 5)
    changed = _compared(second)["routes"][0]
    assert (changed["route"], changed["status"]) == ("GET /r24", "GREW")
    assert changed["baselineCpuSamples"] == 16  # its baseline is beyond the twenty listed routes


# BootUI code: ResourceProfileService.report(snapshot, query), matchesRoute and matchesRouteDiff
def test_a_query_filters_routes_and_comparison_rows(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(own)
    base = {f"GET /item{number:02}": ("load", 30) for number in range(22)}
    _run(service, monkeypatch, base)
    _run(service, monkeypatch, {**base, "GET /cart": ("checkout", 200)})

    def rows(query: str | None) -> tuple[list[str], int, list[str]]:
        shown = service.status(query)
        compared = [row["route"] for row in _compared(shown)["routes"]]
        return [row["route"] for row in shown["routes"]], shown["routesOmitted"], compared

    assert rows(" /CART ") == (["GET /cart"], 0, ["GET /cart"])
    assert rows("checkout") == (["GET /cart"], 0, ["GET /cart"])  # a hot frame
    assert rows("new") == ([], 0, ["GET /cart"])  # a status of the comparison
    listed, omitted, compared = rows("/item")
    assert (len(listed), omitted, len(compared)) == (20, 2, 20)
    assert rows("  ") == rows(None)
    assert rows("no such route") == ([], 0, [])


def test_while_the_requests_panel_is_off_neither_routes_nor_comparison_rows_are_listed(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own, panel_enabled=lambda _panel: False)
    _run(service, monkeypatch, {"GET /a": ("load", 1)})
    hidden = _run(service, monkeypatch, {"GET /b": ("save", 5)})
    assert (hidden["routes"], _compared(hidden)["routes"]) == ([], [])
    assert _compared(hidden)["deltaCpuSamples"] == 4
    assert "/b" not in json.dumps(service.status("/b"))


def test_metadata_only_hides_the_frames_of_reports_made_under_full(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = _service(own, masker=Masker(Exposure.FULL, True))
    _run(full, monkeypatch, {"GET /a": ("first_function", 9)})
    full.pin_baseline()
    assert "second_function" in json.dumps(_run(full, monkeypatch, {"GET /a": ("second_function", 9)}))
    shut = _service(own, masker=Masker(Exposure.METADATA_ONLY, True))
    shut.latest, shut.baseline, shut.pinned = full.latest, full.baseline, True
    shown = shut.status()
    assert _compared(shown)["routes"][0]["route"] == "GET /a"
    assert _compared(shown)["routes"][0]["frameChanges"] == []
    assert shown["routes"][0]["hotFrames"] == []
    assert report.FRAMES_HIDDEN in shown["limitations"]
    text = json.dumps(shown)
    assert "app.orders" not in text
    assert "_function" not in text
    # the query must not tell either whether a hidden name exists
    assert shut.status("second_function")["routes"] == []
    assert _compared(shut.status("second_function"))["routes"] == []


def test_the_comparison_is_computed_without_the_lock(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(own)
    held: list[bool] = []

    def compare(*args: Any, **options: Any) -> Any:
        held.append(service._lock.locked())
        return comparison.compare_profiles(*args, **options)

    monkeypatch.setattr(profile, "compare_profiles", compare, raising=False)
    _run(service, monkeypatch, {"GET /a": ("load", 1)})
    _run(service, monkeypatch, {"GET /a": ("load", 2)})
    assert held
    assert not any(held)
