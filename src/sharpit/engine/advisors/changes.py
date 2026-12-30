"""What changed between two completed scans of one advisor (port of BootUI ``AdvisorScanDiff`` and the coverage part of
``AdvisorViolationCollector``).

Every claim is directional and fails closed. A finding in both scans is unchanged. A finding only in the current scan is
new only when the previous scan concluded its rule for its scope and kept all of that rule's findings; a finding only in
the previous scan is resolved only when the current scan did. Any other difference is unverified, so a rule that failed,
was skipped, lacked evidence or lost findings to the retention limit never makes a finding look fixed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.report import sanitize_limitations

ALL_SCOPES = "*"
NEW = "NEW"
UNCHANGED = "UNCHANGED"
_MAX_NOTES = 10
_MAX_RESOLVED = 50
_MAX_RULES = 100
_MAX_TEXT = 240
_LINE_SUFFIX = re.compile(r":\d+$")
_LINE_NUMBER = re.compile(r":\d+\b|\bline \d+")

FindingKey = tuple[str, str | None]  # (comparison key, scope)


@dataclass(frozen=True)
class Coverage:
    """The ``(rule, scope)`` pairs a scan evaluated conclusively, and why the others were not.

    ``standing`` names the rules that conclude even when a scan could not read what it is for. ``scopes`` names every
    scope the scan looked at, also one it could not read. A ``bound`` rule compares only two scans whose ``answer``
    (what they were answered with) is the same."""

    concluded: frozenset[tuple[str, str | None]] = frozenset()
    notes: tuple[str, ...] = ()
    standing: frozenset[str] = frozenset()
    scopes: frozenset[str] = frozenset()
    bound: frozenset[str] = frozenset()
    answer: int | None = None

    @classmethod
    def of(cls, rules: Iterable[str], notes: Iterable[str] = (), standing: Iterable[str] = ()) -> Coverage:
        """Every rule in ``rules`` concluded for everything it can see."""
        return cls(frozenset((rule, ALL_SCOPES) for rule in rules), tuple(notes), frozenset(standing))

    @property
    def informative(self) -> bool:
        """Whether the scan is worth comparing the next one with: a rule concluded that is not a standing one."""
        return any(rule not in self.standing for rule, _scope in self.concluded)

    def concludes(self, rule_id: str, scope: str | None) -> bool:
        return (rule_id, scope) in self.concluded or (rule_id, ALL_SCOPES) in self.concluded


@dataclass(frozen=True)
class RuleFindings:
    """One rule's retained findings; ``keys`` and ``markers`` are parallel to ``texts`` when the scan is compared."""

    count: int
    texts: tuple[str, ...]
    fingerprints: tuple[str, ...] | None = None
    keys: tuple[FindingKey, ...] = ()
    markers: tuple[str | None, ...] = ()
    carried: bool = False  # copied from the scan before because the rule was skipped: not evidence of this scan

    @property
    def truncated(self) -> bool:
        return len(self.texts) < self.count


@dataclass(frozen=True)
class ScanIndex:
    """The retained findings of one completed scan; ``coverage`` is ``None`` when the scan is not compared."""

    scan_id: str
    total: int
    retained: int
    rules: dict[str, RuleFindings]
    coverage: Coverage | None = None
    changes: dict[str, Any] | None = None


def comparison_key(finding: Finding) -> str:
    """The key a finding keeps between two scans. A finding located by line number drops the number, so moved code is
    not reported as fixed and new, and takes its message instead, so two problems in one file stay apart."""
    key = finding.identity or finding.target
    unlocated = _LINE_SUFFIX.sub("", key)
    return key if unlocated == key else f"{unlocated}\x1f{_LINE_NUMBER.sub('', finding.message)}"


def not_compared(previous_scan_id: str, coverage: Coverage) -> dict[str, Any]:
    """The comparison of a scan that evaluated no rule."""
    notes = ["This scan could not evaluate any rule, so it was not compared with the previous scan.", *coverage.notes]
    return _changes(previous_scan_id, notes)


@dataclass
class _RuleChange:
    markers: list[str | None]
    unchanged: int = 0
    new: int = 0
    unverified: int = 0
    resolved: list[str] = field(default_factory=list[str])

    def mark(self, indexes: Iterable[int], marker: str) -> None:
        for index in indexes:
            self.markers[index] = marker

    def to_dto(self, rule_id: str) -> dict[str, Any]:
        return {
            "ruleId": rule_id,
            "newCount": self.new,
            "resolvedCount": len(self.resolved),
            "unverifiedCount": self.unverified,
        }


def compare(previous: ScanIndex, current: ScanIndex) -> tuple[dict[str, Any], dict[str, RuleFindings]]:
    """``AdvisorChangesDto`` and the current rules, each with one marker per retained finding."""
    before_coverage, after_coverage = previous.coverage or Coverage(), current.coverage or Coverage()
    changed: dict[str, _RuleChange] = {}
    rules = dict(current.rules)
    for rule_id in dict.fromkeys([*current.rules, *previous.rules]):
        after = current.rules.get(rule_id)
        change = _compare_rule(rule_id, previous.rules.get(rule_id), after, before_coverage, after_coverage)
        changed[rule_id] = change
        if after is not None and not after.carried:
            rules[rule_id] = RuleFindings(
                after.count, after.texts, after.fingerprints, after.keys, tuple(change.markers)
            )
    unverified = sum(c.unverified for c in changed.values())
    notes = [
        *_truncation_notes(previous, current),
        *_unverified_notes(unverified),
        *after_coverage.notes,
        *before_coverage.notes,
    ]
    return _changes(previous.scan_id, notes, changed), rules


def _compare_rule(
    rule_id: str,
    before: RuleFindings | None,
    after: RuleFindings | None,
    before_coverage: Coverage,
    after_coverage: Coverage,
) -> _RuleChange:
    old = before or RuleFindings(0, ())
    new = after if after is not None and not after.carried else RuleFindings(0, ())
    change = _RuleChange([None] * len(new.texts))
    old_groups, new_groups = _group(old.keys), _group(new.keys)
    comparable = rule_id not in after_coverage.bound or before_coverage.answer == after_coverage.answer
    for key in dict.fromkeys([*new_groups, *old_groups]):
        kept, added, gone = _pair(old.texts, old_groups.get(key, []), new.texts, new_groups.get(key, []))
        change.unchanged += len(kept)
        change.mark(kept, UNCHANGED)
        if comparable and before_coverage.concludes(rule_id, key[1]) and not old.truncated:
            change.new += len(added)
            change.mark(added, NEW)
        else:
            change.unverified += len(added)
        if comparable and after_coverage.concludes(rule_id, key[1]) and not new.truncated:
            change.resolved += [old.texts[index] for index in gone]
        else:
            change.unverified += len(gone)
    return change


def _group(keys: Sequence[FindingKey]) -> dict[FindingKey, list[int]]:
    groups: dict[FindingKey, list[int]] = {}
    for index, key in enumerate(keys):
        groups.setdefault(key, []).append(index)
    return groups


def _pair(
    old_texts: Sequence[str], old: Sequence[int], new_texts: Sequence[str], new: Sequence[int]
) -> tuple[list[int], list[int], list[int]]:
    """Match the findings under one key as a multiset: ``(kept, added)`` indexes of the new scan and ``gone`` ones of
    the old. Equal texts pair first, so the text reported as resolved is the one that is gone."""
    by_text: dict[str, list[int]] = {}
    for index in old:
        by_text.setdefault(old_texts[index], []).append(index)
    kept: list[int] = []
    added: list[int] = []
    for index in new:
        same = by_text.get(new_texts[index])
        if same:
            same.pop()
            kept.append(index)
        else:
            added.append(index)
    gone = sorted(index for indexes in by_text.values() for index in indexes)
    common = min(len(added), len(gone))
    return [*kept, *added[:common]], added[common:], gone[common:]


def _truncation_notes(previous: ScanIndex, current: ScanIndex) -> list[str]:
    notes: list[str] = []
    if current.retained < current.total:
        notes.append(
            f"This scan retained {current.retained} of {current.total} findings, so findings of truncated rules cannot "
            "be shown as resolved."
        )
    if previous.retained < previous.total:
        notes.append(
            f"The previous scan retained {previous.retained} of {previous.total} findings, so findings of truncated "
            "rules cannot be shown as new."
        )
    return notes


def _unverified_notes(unverified: int) -> list[str]:
    if not unverified:
        return []
    return [
        f"{unverified} finding(s) were not compared because a scan did not fully evaluate their rule (an error, a "
        "skipped check, incomplete evidence, or truncated details)."
    ]


def _changes(
    previous_scan_id: str, notes: Sequence[str], changed: Mapping[str, _RuleChange] | None = None
) -> dict[str, Any]:
    """``AdvisorChangesDto``, bounded; ``unkeyedCount`` is 0 because every sharpit finding has a key."""
    by_rule = changed or {}
    resolved = [{"ruleId": r, "text": text[:_MAX_TEXT]} for r, c in by_rule.items() for text in c.resolved]
    rules = [c.to_dto(r) for r, c in by_rule.items() if c.new or c.resolved or c.unverified]
    return {
        "previousScanId": previous_scan_id,
        "complete": not notes,
        "newCount": sum(c.new for c in by_rule.values()),
        "resolvedCount": len(resolved),
        "unchangedCount": sum(c.unchanged for c in by_rule.values()),
        "unkeyedCount": 0,
        "resolved": resolved[:_MAX_RESOLVED],
        "notes": sanitize_limitations(notes)[:_MAX_NOTES],
        "unverifiedCount": sum(c.unverified for c in by_rule.values()),
        "rules": rules[:_MAX_RULES],
    }
