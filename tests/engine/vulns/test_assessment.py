"""Unit tests for ``sharpit.engine.collectors.vulns.assessment``."""

from __future__ import annotations

import pytest

from sharpit.engine.collectors.vulns.assessment import assessment, assessment_dto


# ported: DependencyReportsTests.candidateAssessmentCannotUnderstateItsPreviewOrClaimCompleteDetails
def test_candidate_assessment_cannot_understate_its_preview_or_claim_complete_details() -> None:
    with pytest.raises(ValueError, match="Detail assessment requires a complete query"):
        assessment_dto(False, True, [], 0)
    with pytest.raises(ValueError, match="Unassessed advisory candidates require incomplete detail assessment"):
        assessment_dto(True, False, [], -1)
    with pytest.raises(ValueError, match="Unassessed advisory candidates require incomplete detail assessment"):
        assessment_dto(True, False, ["UNFETCHED"], 0)
    with pytest.raises(ValueError, match="Unassessed advisory candidates require incomplete detail assessment"):
        assessment_dto(True, True, ["UNFETCHED"], 1)
    with pytest.raises(ValueError, match="Unassessed advisory candidates require incomplete detail assessment"):
        assessment_dto(True, True, [], 1)
    with pytest.raises(ValueError, match="Detail assessment requires a complete query"):
        assessment(False, True, ())


# ported: DependencyReportsTests.candidatePreviewIsBoundedWithoutInventingFindingsOrLosingTheAssociationCount
def test_candidate_preview_is_bounded_without_inventing_findings_or_losing_the_association_count() -> None:
    ids = [f"CANDIDATE-{i}" for i in range(105)]
    ids.append("CANDIDATE-0")
    ids.append("x" * 241)
    ids.append("control\nid")
    result = assessment(True, False, ids)
    ids.clear()

    assert list(result) == [
        "queryComplete",
        "detailAssessmentComplete",
        "unassessedAdvisoryIds",
        "unassessedAdvisoryCount",
    ]
    assert result["queryComplete"] is True
    assert result["detailAssessmentComplete"] is False
    assert result["unassessedAdvisoryCount"] == 107
    assert len(result["unassessedAdvisoryIds"]) == 100
    assert result["unassessedAdvisoryIds"][:2] == ["CANDIDATE-0", "CANDIDATE-1"]
    assert all(len(item) <= 240 and "\n" not in item for item in result["unassessedAdvisoryIds"])

    unsafe = assessment(True, False, ["x" * 241, "control\nid", "\x00bad", "\x7fdel", "   "])
    assert unsafe["unassessedAdvisoryIds"] == []
    assert unsafe["unassessedAdvisoryCount"] == 5
    assert unsafe["detailAssessmentComplete"] is False


def test_java_non_whitespace_space_separators_remain_candidate_ids() -> None:
    result = assessment(True, False, ["\u00a0", "\u2007"])

    assert len(result["unassessedAdvisoryIds"]) == 2


def test_java_line_and_paragraph_separators_are_blank_candidate_ids() -> None:
    result = assessment(True, False, ["\u2028", "\u2029", "GHSA-x"])

    assert result["unassessedAdvisoryIds"] == ["GHSA-x"]
