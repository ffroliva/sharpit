"""Dependency assessment DTO and unassessed candidate preview builder.

Port of BootUI ``DependencyAssessmentDto`` and ``DependencyReports.assessment``.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from typing import Any

MAX_UNASSESSED_ADVISORY_IDS = 100
MAX_ADVISORY_ID_LENGTH = 240
_JAVA_WHITESPACE_CONTROLS = frozenset("\t\n\v\f\r\x1c\x1d\x1e\x1f")
_JAVA_NON_WHITESPACE_SPACE_SEPARATORS = frozenset("\u00a0\u2007\u202f")


def _is_java_blank(value: str) -> bool:
    return all(
        char in _JAVA_WHITESPACE_CONTROLS
        or (unicodedata.category(char) in {"Zs", "Zl", "Zp"} and char not in _JAVA_NON_WHITESPACE_SPACE_SEPARATORS)
        for char in value
    )


def _valid_candidate_id(vuln_id: object) -> bool:
    return (
        isinstance(vuln_id, str)
        and not _is_java_blank(vuln_id)
        and len(vuln_id) <= MAX_ADVISORY_ID_LENGTH
        and not any(unicodedata.category(ch) == "Cc" for ch in vuln_id)
    )


def assessment_dto(
    query_complete: bool,
    detail_assessment_complete: bool,
    unassessed_advisory_ids: Iterable[str] = (),
    unassessed_advisory_count: int | None = 0,
) -> dict[str, Any]:
    """Build a ``DependencyAssessmentDto`` dict and enforce BootUI's invariants."""
    ids = list(unassessed_advisory_ids)
    count = 0 if unassessed_advisory_count is None else unassessed_advisory_count
    if detail_assessment_complete and not query_complete:
        raise ValueError("Detail assessment requires a complete query")
    if count < len(ids) or (detail_assessment_complete and (count > 0 or bool(ids))):
        raise ValueError("Unassessed advisory candidates require incomplete detail assessment")
    return {
        "queryComplete": query_complete,
        "detailAssessmentComplete": detail_assessment_complete,
        "unassessedAdvisoryIds": ids,
        "unassessedAdvisoryCount": count,
    }


def assessment(query_complete: bool, detail_complete: bool, unassessed_ids: Iterable[str]) -> dict[str, Any]:
    """Retain query-only candidates independently of parsed findings and of the advisory-fetch cap."""
    distinct = list(dict.fromkeys(unassessed_ids))
    preview = [vuln_id for vuln_id in distinct if _valid_candidate_id(vuln_id)][:MAX_UNASSESSED_ADVISORY_IDS]
    return assessment_dto(query_complete, detail_complete and not distinct, preview, len(distinct))
