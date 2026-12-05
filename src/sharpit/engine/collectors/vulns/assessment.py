"""Dependency assessment DTO and unassessed candidate preview builder.

Port of BootUI ``DependencyAssessmentDto`` and ``DependencyReports.assessment``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

MAX_UNASSESSED_ADVISORY_IDS = 100
MAX_ADVISORY_ID_LENGTH = 240


def assessment_dto(
    query_complete: bool,
    detail_assessment_complete: bool,
    unassessed_advisory_ids: Iterable[str] = (),
    unassessed_advisory_count: int | None = 0,
) -> dict[str, Any]:
    """Build a ``DependencyAssessmentDto`` dict (stub for tests-first red check)."""
    return {
        "queryComplete": False,
        "detailAssessmentComplete": False,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }


def assessment(query_complete: bool, detail_complete: bool, unassessed_ids: Iterable[str]) -> dict[str, Any]:
    """Retain query-only advisory candidates independently of parsed findings (stub for tests-first red check)."""
    return {
        "queryComplete": query_complete,
        "detailAssessmentComplete": detail_complete,
        "unassessedAdvisoryIds": [],
        "unassessedAdvisoryCount": 0,
    }
