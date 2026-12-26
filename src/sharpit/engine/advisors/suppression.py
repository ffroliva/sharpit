"""The dismissed findings a report lists, each with its state in the last scan (port of ``AdvisorSuppression``)."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.dismissals import DismissedFinding, count_without_note, is_blank_note

MATCHED = "MATCHED"  # the scan reports the finding
ORPHANED = "ORPHANED"  # the scan concluded the rule for the finding's scope and no longer reports it
UNVERIFIED = "UNVERIFIED"  # the scan cannot tell whether the finding still exists
UNKNOWN_RULE = "UNKNOWN_RULE"  # the advisor has no such rule
MAX_LISTED = 100


def suppression(
    dismissed: Sequence[DismissedFinding],
    *,
    catalog: Collection[str],
    dismissed_rules: Collection[str],
    reported: Mapping[str, Sequence[str]],
    coverage: Coverage,
    note_required: bool,
    mask: Callable[[str], str],
) -> dict[str, Any]:
    """``AdvisorSuppressionDto``. ``reported`` holds the identities the last scan found, per rule: every one, not only
    the retained ones, so no rule is ever matched incompletely (``incompleteRules``)."""

    def state(finding: DismissedFinding) -> str:
        if finding.rule_id not in catalog:
            return UNKNOWN_RULE
        if finding.identity in reported.get(finding.rule_id, ()):
            return MATCHED
        scopes = (None, _scope(finding.identity, coverage.scopes))
        return ORPHANED if any(coverage.concludes(finding.rule_id, scope) for scope in scopes) else UNVERIFIED

    pairs = {(finding.rule_id, finding.identity) for finding in dismissed}
    return {
        "suppressedFindings": sum(
            (rule, identity) in pairs
            for rule, identities in reported.items()
            if rule not in dismissed_rules
            for identity in identities
        ),
        "incompleteRules": [],
        "findings": [
            {"ruleId": finding.rule_id, "identity": mask(finding.identity), "state": state(finding)}
            for finding in _listed(dismissed)
        ],
        "omitted": max(0, len(dismissed) - MAX_LISTED),
        "withoutNote": count_without_note(dismissed),
        "noteRequired": note_required,
    }


def _listed(dismissed: Sequence[DismissedFinding]) -> Sequence[DismissedFinding]:
    """All of them in order; when the list is cut, those without a note first, since they are the ones to review."""
    if len(dismissed) <= MAX_LISTED:
        return dismissed
    return sorted(dismissed, key=lambda finding: not is_blank_note(finding.note))[:MAX_LISTED]


def _scope(identity: str, scopes: Collection[str]) -> str | None:
    """The scanned datasource an identity names (``AdvisorFindingIdentity.scope``), None when there is none.

    A name is stored as it is and may hold the separator, so it is matched whole and before a ``key=`` part."""
    named = [scope for scope in scopes if re.match(rf"ds={re.escape(scope)}\|[\w-]+=", identity)]
    return max(named, key=len, default=None)
