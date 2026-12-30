"""Profile resources before a session (BootUI ``ResourceProfileService``): reading and stopping start nothing."""

from __future__ import annotations

import threading

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.profile import RESOURCES_OFF, ResourceProfile
from sharpit.engine.collectors.insights.resource_profile.sampler import StackSampler
from sharpit.engine.collectors.insights.service import DISABLED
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
