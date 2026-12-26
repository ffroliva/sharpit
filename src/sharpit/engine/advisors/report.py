"""Advisor report helpers (port of BootUI ``SeverityOrder.occurrenceCounts``, ``RestApiScanner.applyDismissals`` and
the ``AdvisorEvidenceDto`` constructor)."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from sharpit.engine.advisors.rules import SAMPLE_LIMIT, SEVERITIES, Severity, severity_rank
from sharpit.engine.masking import Exposure, Masker

UNKNOWN_EVIDENCE = "Assessment evidence is unavailable."
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")  # Java \p{Cntrl}
_MAX_LIMITATION = 240
_MAX_LIMITATIONS = 20
_MASKER = Masker(Exposure.MASKED, True)


def severity_counts(results: Iterable[tuple[str, int]], severities: Sequence[str]) -> list[dict[str, Any]]:
    """One ``{severity, count}`` per given severity, zeros included; ``results`` are ``(severity, occurrences)`` pairs
    and a severity outside ``severities`` is skipped."""
    counts = dict.fromkeys(severities, 0)
    for severity, occurrences in results:
        if severity in counts:
            counts[severity] += occurrences
    return [{"severity": s, "count": c} for s, c in counts.items()]


def apply_dismissals(
    report: Mapping[str, Any],
    dismissed: Collection[str],
    occurrences: Mapping[str, Sequence[tuple[str, str, str, Severity]]] | None = None,
    dismissed_pairs: Collection[tuple[str, str]] = (),
) -> dict[str, Any]:
    """A copy of ``report`` with each result's ``dismissed`` set and ``violationsFound``, ``severityCounts`` and
    ``scan.violationsFound`` recomputed from the active failing rules. The input is never mutated.

    ``occurrences`` maps a rule id to ``(fingerprint, text, identity_or_target, severity)`` tuples in violation order.
    A dismissed fingerprint or pair removes that occurrence from the rule's count; samples refill from the remaining
    ones, up to ``SAMPLE_LIMIT``. A rule whose every occurrence is dismissed stays ``dismissed: false``, with count 0
    and status ``PASS`` (spec §5.6)."""
    marked = [_mark(r, dismissed, (occurrences or {}).get(r["id"]), dismissed_pairs) for r in report["results"]]
    active = [r for r in marked if not r["dismissed"] and r["status"] == "VIOLATION"]

    counted = [
        entry
        for result in active
        for entry in _counted(result, (occurrences or {}).get(result["id"]), dismissed, dismissed_pairs)
    ]
    return {
        **report,
        "violationsFound": len(active),
        "severityCounts": severity_counts(counted, SEVERITIES),
        "scan": {**report["scan"], "violationsFound": len(active)},
        "results": marked,
    }


def _remaining(
    rule_id: str,
    occurrences: Sequence[tuple[str, str, str, Severity]],
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[tuple[str, Severity]]:
    """The ``(text, severity)`` of each occurrence that no dismissal covers."""
    return [
        (text, severity)
        for fingerprint, text, identity_or_target, severity in occurrences
        if fingerprint not in dismissed and (rule_id, identity_or_target) not in dismissed_pairs
    ]


def _counted(
    result: dict[str, Any],
    occurrences: Sequence[tuple[str, str, str, Severity]] | None,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[tuple[str, int]]:
    if occurrences is None:
        return [(result["severity"], result["violationCount"])]
    return [(severity, 1) for _, severity in _remaining(result["id"], occurrences, dismissed, dismissed_pairs)]


def _mark(
    result: dict[str, Any],
    dismissed: Collection[str],
    occurrences: Sequence[tuple[str, str, str, Severity]] | None,
    dismissed_pairs: Collection[tuple[str, str]],
) -> dict[str, Any]:
    if result["id"] in dismissed:
        return {**result, "dismissed": True}
    remaining = _remaining(result["id"], occurrences or (), dismissed, dismissed_pairs)
    if len(remaining) == len(occurrences or ()):
        return {**result, "dismissed": False}
    return {
        **result,
        "dismissed": False,  # only a dismissed rule id is restorable by the rule's Restore
        "severity": min((severity for _, severity in remaining), key=severity_rank, default=result["severity"]),
        "status": result["status"] if remaining else "PASS",  # nothing left to fail on
        "violationCount": len(remaining),
        "sampleViolations": [text for text, _ in remaining[:SAMPLE_LIMIT]],
    }


def _cut(value: str) -> str:
    """The first 240 characters. The text is masked later, and the start of a cut key looks like no key: a word the cut
    would divide is masked whole first, and one that may be an unknown key goes; a longer one is no key."""
    start = value.rfind(" ", 0, _MAX_LIMITATION) + 1
    word = value[start:].partition(" ")[0]
    shown = _MASKER.mask_text(word) or ""
    if shown == word and _MAX_LIMITATION - start < len(word) <= _MAX_LIMITATION:
        shown = ""
    return f"{value[:start]}{shown}"[:_MAX_LIMITATION].strip()


def sanitize_limitations(items: Iterable[str | None] | None) -> list[str]:
    """Controls to spaces, stripped, blanks dropped, each ≤ 240 chars (cut at a word), distinct, at most 20."""
    out: list[str] = []
    for item in items or ():
        if item is None:
            continue
        value = _CONTROL.sub(" ", item).strip()
        if len(value) > _MAX_LIMITATION:
            value = _cut(value)
        if value and value not in out:
            out.append(value)
            if len(out) == _MAX_LIMITATIONS:
                break
    return out


def evidence(
    usable: bool = False, coverage_complete: bool = False, limitations: Iterable[str] | None = None
) -> dict[str, Any]:
    """``AdvisorEvidenceDto``; no arguments gives ``AdvisorEvidenceDto.unknown()``."""
    if limitations is None and not usable and not coverage_complete:
        limitations = [UNKNOWN_EVIDENCE]
    return {"usable": usable, "coverageComplete": coverage_complete, "limitations": sanitize_limitations(limitations)}
