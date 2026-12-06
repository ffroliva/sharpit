"""Request journal profiles (BootUI ``RequestJournalProfiles``; Phase 2 R1)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from sharpit.engine.masking import Exposure, Masker

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.context import SharpitContext

MINIMUM_ROUTE_REQUESTS = 5
MAX_GC_PAUSES = 64
MAX_TOUCHED = 50
MAX_AUTHORIZATIONS = 50
DEFAULT_MAX_HANDOFF_MILLIS = 300_000

DISABLED = "Live Activity reads the runtime journal, which is disabled (SHARPIT_RUNTIME_JOURNAL_ENABLED=false)."

DTO_KEYS = (
    "available",
    "unavailableReason",
    "requestId",
    "route",
    "startedAt",
    "durationMicros",
    "status",
    "resources",
    "timeline",
    "gcPauses",
    "routeComparison",
    "touched",
    "notes",
    "orm",
    "handoffs",
    "lateHandoffs",
    "authorizations",
    "baselineComparison",
)


def safe_request_id(request_id: str | None, _masker: Masker) -> str | None:
    return request_id


def not_retained_reason(request_id: str | None) -> str:
    return "" if request_id is None else request_id


def not_retained(_profile: Mapping[str, Any] | None, _request_id: str | None) -> bool:
    return False


def unavailable(request_id: str | None, reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "unavailableReason": reason,
        "requestId": request_id,
        "route": None,
        "startedAt": None,
        "durationMicros": None,
        "status": None,
        "resources": None,
        "timeline": [],
        "gcPauses": [],
        "routeComparison": None,
        "touched": {
            "tables": [],
            "dataSources": [],
            "transactions": [],
            "caches": [],
            "messages": [],
            "restCalls": [],
            "logTemplates": [],
            "models": [],
        },
        "notes": [],
        "orm": None,
        "handoffs": [],
        "lateHandoffs": None,
        "authorizations": [],
        "baselineComparison": None,
    }


def profile_from_events(
    status: Mapping[str, Any],
    records: Mapping[str, tuple[dict[str, object], ...]],
    horizon: int | None,
    request_id: str | None,
    *,
    masker: Masker | None = None,
    panel_enabled: Callable[[str], bool] | None = None,
    slow_threshold_ms: int = 1_000,
    n_plus_one_threshold: int = 5,
    evicted_request_of: Callable[[str], bool] | None = None,
    max_handoff_millis: int = DEFAULT_MAX_HANDOFF_MILLIS,
    enabled: bool = True,
) -> dict[str, Any]:
    del status, records, horizon, panel_enabled, slow_threshold_ms, n_plus_one_threshold
    del evicted_request_of, max_handoff_millis, enabled
    return unavailable(safe_request_id(request_id, masker or Masker(Exposure.MASKED, True)), "stub")


class RequestJournalProfiles:
    def __init__(
        self,
        journal: RuntimeJournal | None,
        slow_threshold_ms: int = 1_000,
        n_plus_one_threshold: int = 5,
        panel_enabled: Callable[[str], bool] | None = None,
        masker: Masker | None = None,
        *,
        max_handoff_millis: int = DEFAULT_MAX_HANDOFF_MILLIS,
    ) -> None:
        self.journal = journal
        self.slow_threshold_ms = slow_threshold_ms
        self.n_plus_one_threshold = n_plus_one_threshold
        self.panel_enabled = panel_enabled
        self.masker = masker or (journal.masker if journal is not None else Masker(Exposure.MASKED, True))
        self.max_handoff_millis = max_handoff_millis

    def profile(self, request_id: str | None) -> dict[str, Any]:
        return unavailable(safe_request_id(request_id, self.masker), "stub")


def request_journal_profile(ctx: SharpitContext, request_id: str) -> dict[str, Any]:
    return unavailable(safe_request_id(request_id, ctx.masker), "stub")
