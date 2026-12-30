"""Which findings the default list shows (BootUI ``ExternalValidation`` and ``DefaultListing`` at v2.8.0).

Whole-kind default-list eligibility across the browser panel, MCP, and CLI is copied verbatim from BootUI's
``ExternalValidation.build`` (``ExternalValidation.java:68-115``). Kinds marked ``PASSED`` or ``NOT_VALIDATED``
participate in the review-candidate default list subject to each kind's own per-row prominence rules; kinds marked
``FAILED``, ``NOT_LISTED``, or ``NOT_JUDGED`` stay out of the default list. The outcome is never shown; only whether a
row is listed and its reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from sharpit.engine.collectors.insights.finding import Finding


class Outcome(Enum):
    PASSED = "passed"  # listed
    NOT_VALIDATED = "not-validated"  # silent or never exercised: listed
    FAILED = "failed"  # folded into the panel that shows the same evidence
    UNDER_SAMPLED = "under-sampled"
    NOT_LISTED = "not-listed"  # not listed by design
    NOT_JUDGED = "not-judged"  # added after the gate: rows of its own panel

    @property
    def listed(self) -> bool:
        return self in {Outcome.PASSED, Outcome.NOT_VALIDATED}


@dataclass(frozen=True)
class Entry:
    kind: str
    outcome: Outcome
    unlisted_reason: str | None


MEMORY = "Garbage collection and heap rows are reached from the Memory panel rather than listed by default."
ON_REQUEST = "Its rows appear when all rows are shown, or when a search or a query names this check or its route."
OWN_PANEL = "Its rows are shown in their own panel rather than listed by default."
_FOLDED = {
    "route-time-breakdown": "A request's Why this route is slow, in Live Activity, shows its route's breakdown.",
}
_OUTCOMES = {  # ExternalValidation.build at BootUI v2.8.0, in its order
    "route-time-breakdown": Outcome.FAILED,
    "route-latency-outliers": Outcome.NOT_VALIDATED,
    "repeated-selects": Outcome.NOT_VALIDATED,
    "lazy-sql-after-handler": Outcome.PASSED,
    "exception-hotspots": Outcome.PASSED,
    "errors-behind-2xx": Outcome.PASSED,
    "connections-per-request": Outcome.NOT_VALIDATED,
    "safe-method-dml": Outcome.NOT_VALIDATED,
    "transaction-across-remote-call": Outcome.NOT_VALIDATED,
    "split-transaction-writes": Outcome.NOT_VALIDATED,
    "unbatched-write-loop": Outcome.NOT_VALIDATED,
    "after-commit-writes": Outcome.NOT_VALIDATED,
    "transactional-listener-skipped": Outcome.NOT_VALIDATED,
    "proxy-bypass": Outcome.NOT_VALIDATED,
    "framework-warnings-by-route": Outcome.PASSED,
    "event-loop-blocking": Outcome.NOT_VALIDATED,
    "ai-usage-by-route": Outcome.PASSED,
    "anonymous-data-reach": Outcome.NOT_VALIDATED,
    "anonymous-success-on-restricted-route": Outcome.NOT_VALIDATED,
    "orm-auto-flush": Outcome.NOT_VALIDATED,
    "large-persistence-context": Outcome.NOT_VALIDATED,
    "slow-flush": Outcome.NOT_VALIDATED,
    "connection-reacquisition": Outcome.NOT_VALIDATED,
    "pool-demand": Outcome.NOT_VALIDATED,
    "readonly-candidate-transaction": Outcome.PASSED,
    "paged-without-order": Outcome.NOT_VALIDATED,
    "large-result-set": Outcome.NOT_VALIDATED,
    "gc-inflated-latency": Outcome.NOT_LISTED,
    "heap-growth-after-gc": Outcome.NOT_LISTED,
    "work-after-response": Outcome.NOT_VALIDATED,
    "changed-code-not-executed": Outcome.PASSED,
    **dict.fromkeys(  # M5's observations: Side Effects, Code Paths and Code Inventory rows until they pass the gate
        (
            "exceptions-caught-in-code",
            "hidden-outbound-calls",
            "thread-local-left-set",
            "resource-not-closed",
            "threads-per-request",
            "request-input-in-sink",
        ),
        Outcome.NOT_JUDGED,
    ),
}
_REASONS = {Outcome.UNDER_SAMPLED: ON_REQUEST, Outcome.NOT_JUDGED: OWN_PANEL, Outcome.NOT_LISTED: MEMORY}


def _entry(kind: str, outcome: Outcome) -> Entry:
    if outcome.listed:
        return Entry(kind, outcome, None)
    reason = _FOLDED.get(kind) or _REASONS[outcome]
    return Entry(kind, outcome, reason)


KINDS: dict[str, Entry] = {kind: _entry(kind, outcome) for kind, outcome in _OUTCOMES.items()}


def of(kind: str) -> Entry:
    """``kind``'s entry; a kind this registry does not name was added after the gate and is not judged."""
    return KINDS.get(kind) or Entry(kind, Outcome.NOT_JUDGED, OWN_PANEL)


def apply(kind: str, finding: Finding) -> Finding:
    """``finding`` of ``kind``; when the kind's gate says unlisted, its reason replaces the row's own."""
    entry = of(kind)
    return finding if entry.outcome.listed else finding.unlisted_whole(entry.unlisted_reason)
