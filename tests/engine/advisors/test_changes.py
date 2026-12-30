"""The comparison of two advisor scans: ``violationDetails.changes`` and the page markers (``AdvisorScanDiff``)."""

import json
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.retention import AdvisorViolationError
from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.advisors.scan import AdvisorScan, Evaluation, ScanSpec, Scope
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight

SPEC = ScanSpec("fake", "sharpit fake", "Fake advisor disclaimer.", "Fake advisor has not run yet.")
RULES = tuple(RuleDefinition(r, r, "Category", "HIGH", "d", "r", "https://example.invalid/") for r in ("R1", "R2"))
SECRET = "password=hunter2sharpit"


def _finding(rule: str, key: str, text: str | None = None, scope: str | None = None) -> Finding:
    return Finding(rule, "fake", "HIGH", key, text or f"text {key}", identity=f"key={key}", scope=scope)


def _done(*findings: Finding, concluded: tuple[str, ...] = (), **fields: Any) -> Evaluation:
    """A complete scan; a finding also concludes its rule, as an advisor would."""
    rules = tuple(dict.fromkeys([*(f.rule_id for f in findings), *concluded]))
    return Evaluation("SCANNED", "done", rules, findings, evidence(True, True, []), **fields)


NO_SOURCE = "No datasource was found, so no rule could run."
OUTAGE = Evaluation("DISABLED", "off", (), (), evidence(False, False, [NO_SOURCE]))


class Scans:
    """An advisor whose scans are scripted; ``scan`` returns the report's ``violationDetails``."""

    def __init__(self, tmp_path: Path, max_retained: int = 10_000) -> None:
        self.core = AdvisorScan(
            SPEC,
            RULES,
            lambda done: done,
            scope=lambda _done: Scope(),
            dismissals=DismissalStore(tmp_path),
            masker=Masker(Exposure.MASKED, True),
            single_flight=SingleFlight(),
            max_retained=max_retained,
        )

    def scan(self, done: Evaluation) -> dict[str, Any]:
        return self.core.scan(done)["violationDetails"]

    def changes(self, *scans: Evaluation) -> dict[str, Any]:
        """The changes of the last of ``scans``; an empty comparison when there is none, so a key can be asserted."""
        return [self.scan(done) for done in scans][-1]["changes"] or {}

    def markers(self, rule: str = "R1", offset: int = 0, limit: int = 100) -> Any:
        scan_id = self.core.report()["violationDetails"]["scanId"]
        return self.core.violations(rule, scan_id, offset, limit).get("changes")


@pytest.fixture
def scans(tmp_path: Path) -> Scans:
    return Scans(tmp_path)


def _count(changes: dict[str, Any]) -> tuple[Any, ...]:
    """(new, resolved, unchanged, unverified, complete)."""
    names = ("newCount", "resolvedCount", "unchangedCount", "unverifiedCount", "complete")
    return tuple(changes.get(name) for name in names)


# ported: AdvisorScanStateChangesTests.theFirstScanHasNoChangesAndAnUntrackedStateNeverHasAny
def test_the_first_scan_has_no_changes(scans: Scans):
    first = scans.scan(_done(_finding("R1", "a")))
    assert first["changes"] is None
    assert scans.markers() == []


# ported: AdvisorScanStateChangesTests.anIdenticalRescanReportsEverythingUnchangedAndCompleteAndMarksEachFinding
def test_an_identical_rescan_is_unchanged_and_complete(scans: Scans):
    done = _done(_finding("R1", "a"), _finding("R1", "b"), _finding("R2", "c"))
    first = scans.scan(done)
    assert scans.scan(done)["changes"] == {
        "previousScanId": first["scanId"],
        "complete": True,
        "newCount": 0,
        "resolvedCount": 0,
        "unchangedCount": 3,
        "unkeyedCount": 0,
        "resolved": [],
        "notes": [],
        "unverifiedCount": 0,
        "rules": [],
    }
    assert scans.markers() == ["UNCHANGED", "UNCHANGED"]


# ported: AdvisorScanStateChangesTests.oneFixedFindingIsResolvedAndANewOneIsMarkedNew
def test_a_fixed_finding_is_resolved_and_a_new_one_is_new(scans: Scans):
    changes = scans.changes(
        _done(_finding("R1", "a"), _finding("R1", "b")), _done(_finding("R1", "b"), _finding("R1", "c"))
    )
    assert _count(changes) == (1, 1, 1, 0, True)
    assert changes["resolved"] == [{"ruleId": "R1", "text": "text a"}]
    assert changes["rules"] == [{"ruleId": "R1", "newCount": 1, "resolvedCount": 1, "unverifiedCount": 0}]
    assert scans.markers() == ["UNCHANGED", "NEW"]


# ported: AdvisorScanStateChangesTests.aRuleThatFixedItsLastFindingIsResolvedAndAFirstFindingIsNew
def test_a_rule_that_fixed_its_last_finding_is_resolved_and_a_first_finding_is_new(scans: Scans):
    assert _count(scans.changes(_done(_finding("R1", "a")), _done(concluded=("R1",)))) == (0, 1, 0, 0, True)
    assert _count(scans.changes(_done(_finding("R1", "a")))) == (1, 0, 0, 0, True)


# ported: AdvisorScanStateChangesTests.aRuleThatDidNotConcludeNeverMakesAFindingLookResolved
def test_a_rule_that_did_not_run_is_unknown_never_fixed(scans: Scans):
    changes = scans.changes(_done(_finding("R1", "a"), _finding("R2", "b")), _done(concluded=("R2",)))
    assert _count(changes) == (0, 1, 0, 1, False)
    assert [r["ruleId"] for r in changes["resolved"]] == ["R2"]
    assert {"ruleId": "R1", "newCount": 0, "resolvedCount": 0, "unverifiedCount": 1} in changes["rules"]
    assert changes["notes"] == [
        "1 finding(s) were not compared because a scan did not fully evaluate their rule (an error, a skipped check, "
        "incomplete evidence, or truncated details)."
    ]


# ported: AdvisorScanStateChangesTests.aFindingIsNotNewWhenThePreviousScanDidNotConcludeItsRule
def test_a_finding_is_not_new_when_the_previous_scan_did_not_conclude_its_rule(scans: Scans):
    changes = scans.changes(_done(concluded=("R2",)), _done(_finding("R1", "a"), concluded=("R2",)))
    assert _count(changes) == (0, 0, 0, 1, False)
    assert scans.markers() == []


# ported: AdvisorScanStateChangesTests.anUnverifiedScopeBlocksOnlyItsOwnFindings
def test_an_unread_scope_blocks_only_its_own_findings(scans: Scans):
    both = _done(_finding("R1", "a", scope="main"), _finding("R1", "b", scope="other"))
    one = _done(concluded=("R1",), coverage=Coverage(frozenset({("R1", "main")}), ("other was not read.",)))
    changes = scans.changes(both, one)
    assert _count(changes) == (0, 1, 0, 1, False)
    assert [r["text"] for r in changes["resolved"]] == ["text a"]
    assert changes["notes"][1:] == ["other was not read."]


# ported: AdvisorScanStateChangesTests.truncatedRetentionNeverClaimsResolutionOrNewnessForTheTruncatedRule
def test_truncated_details_claim_neither_resolved_nor_new(tmp_path: Path):
    scans = Scans(tmp_path, max_retained=2)
    changes = scans.changes(
        _done(*(_finding("R1", key) for key in "abc")), _done(*(_finding("R1", key) for key in "bcd"))
    )
    assert _count(changes) == (0, 0, 1, 2, False)
    assert changes["notes"][:2] == [
        "This scan retained 2 of 3 findings, so findings of truncated rules cannot be shown as resolved.",
        "The previous scan retained 2 of 3 findings, so findings of truncated rules cannot be shown as new.",
    ]


# ported: AdvisorScanStateChangesTests.duplicateIdentitiesAreMatchedAsAMultiset
def test_duplicate_identities_are_matched_as_a_multiset(scans: Scans):
    changes = scans.changes(
        _done(_finding("R1", "a", "text 1"), _finding("R1", "a", "text 2")), _done(_finding("R1", "a", "text 3"))
    )
    assert _count(changes) == (0, 1, 1, 0, True)


def test_a_duplicate_identity_resolves_the_text_that_is_gone(scans: Scans):
    changes = scans.changes(
        _done(_finding("R1", "a", "text 1"), _finding("R1", "a", "text 2")), _done(_finding("R1", "a", "text 2"))
    )
    assert changes.get("resolved") == [{"ruleId": "R1", "text": "text 1"}]


# ported: AdvisorScanStateChangesTests.aScanThatConcludedNothingIsNotComparedAndDoesNotReplaceTheBaseline
def test_a_scan_that_evaluated_nothing_is_not_compared_and_keeps_the_baseline(scans: Scans):
    first = scans.scan(_done(_finding("R1", "a")))["scanId"]
    outage = scans.changes(OUTAGE)
    assert _count(outage) == (0, 0, 0, 0, False)
    assert outage["previousScanId"] == first
    assert outage["notes"] == [
        "This scan could not evaluate any rule, so it was not compared with the previous scan.",
        "No datasource was found, so no rule could run.",
    ]
    recovered = scans.changes(_done(_finding("R1", "a")))
    assert recovered["previousScanId"] == first
    assert _count(recovered) == (0, 0, 1, 0, True)


# ported: AdvisorScanStateChangesTests.anOutageBeforeAnyBaselineLeavesTheFirstRealScanWithoutChanges
def test_an_outage_before_any_baseline_leaves_the_first_real_scan_without_changes(scans: Scans):
    done = _done(_finding("R1", "a"))
    assert [scans.scan(d)["changes"] is None for d in (OUTAGE, done, done)] == [True, True, False]


# ported: AdvisorScanStateChangesTests.theComparisonIgnoresStaleScanIds
def test_a_replaced_scan_is_still_refused(scans: Scans):
    first = scans.scan(_done(_finding("R1", "a")))["scanId"]
    assert scans.changes(_done(_finding("R1", "a"))).get("previousScanId") == first
    with pytest.raises(AdvisorViolationError):
        scans.core.violations("R1", first, 0, 10)


# ported: AdvisorScanStateChangesTests.changesAreAlignedOnEveryPage
def test_markers_are_aligned_on_every_page(scans: Scans):
    scans.scan(_done(*(_finding("R1", f"k{i}") for i in range(6))))
    scans.scan(_done(*(_finding("R1", f"k{i}") for i in range(3, 9))))
    assert scans.markers(offset=0, limit=4) == ["UNCHANGED", "UNCHANGED", "UNCHANGED", "NEW"]
    assert scans.markers(offset=4, limit=4) == ["NEW", "NEW"]


# ported: AdvisorChangesDtoTests.resolvedFindingsRulesAndNotesAreBounded
def test_resolved_findings_and_notes_are_bounded(scans: Scans):
    first = _done(*(_finding("R1", f"k{i}", f"{i:02d}" + "x" * 500) for i in range(80)))
    notes = tuple(f"note {i}\n" + "y" * 400 for i in range(30))
    changes = scans.changes(first, _done(concluded=("R1",), coverage=Coverage.of(["R1"], notes)))
    assert changes.get("resolvedCount") == 80
    assert len(changes["resolved"]) == 50
    assert len(changes["resolved"][0]["text"]) == 240
    assert len(changes["notes"]) == 10
    assert max(map(len, changes["notes"])) == 240
    assert "\n" not in changes["notes"][0]


def test_incomplete_evidence_concludes_no_rule(scans: Scans):
    gap = Evaluation("PARTIAL", "part", ("R1",), (), evidence(True, False, ["app.py: SyntaxError"]))
    changes = scans.changes(_done(_finding("R1", "a")), gap)
    assert _count(changes) == (0, 0, 0, 1, False)
    assert changes["notes"][1:] == ["app.py: SyntaxError"]


def test_a_scan_that_concluded_nothing_does_not_replace_a_baseline_that_did(scans: Scans):
    first = scans.scan(_done(_finding("R1", "a")))["scanId"]
    scans.scan(Evaluation("PARTIAL", "part", ("R1",), (), evidence(True, False, ["app.py: SyntaxError"])))
    changes = scans.changes(_done(concluded=("R1",)))
    assert changes.get("previousScanId") == first
    assert _count(changes) == (0, 1, 0, 0, True)


def test_carried_findings_of_a_skipped_rule_are_unknown_until_the_rule_runs_again(scans: Scans):
    scans.scan(_done(_finding("R1", "a"), concluded=("R2",)))
    skipped = scans.changes(_done(concluded=("R2",), skipped=("R1",)))
    assert _count(skipped) == (0, 0, 0, 1, False)
    assert scans.markers() == []
    assert _count(scans.changes(_done(concluded=("R1", "R2")))) == (0, 1, 0, 0, True)


def _located(line: int, what: str) -> Finding:
    return Finding("R1", "fake", "HIGH", f"app.mod:{line}", f"app.mod:{line} calls {what}()")


def test_moved_code_is_unchanged_not_fixed_and_new(scans: Scans):
    changes = scans.changes(_done(_located(3, "print")), _done(_located(9, "print")))
    assert _count(changes) == (0, 0, 1, 0, True)


def test_another_problem_in_the_same_file_is_new(scans: Scans):
    changes = scans.changes(_done(_located(3, "print")), _done(_located(3, "exec")))
    assert _count(changes) == (1, 1, 0, 0, True)
    assert changes["resolved"] == [{"ruleId": "R1", "text": "app.mod:3 calls print()"}]


def test_changes_hold_no_secret(scans: Scans):
    first = _done(_finding("R1", "a", f"text {SECRET}"))
    changes = scans.changes(first, _done(concluded=("R1",), coverage=Coverage.of(["R1"], [f"note {SECRET}"])))
    assert len(changes.get("resolved", [])) == 1
    assert len(changes["notes"]) == 1
    assert "hunter2" not in json.dumps(changes)
