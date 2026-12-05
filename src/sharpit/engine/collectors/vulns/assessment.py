"""Dependency assessment DTO and unassessed candidate preview builder.

Port of BootUI ``DependencyAssessmentDto`` and ``DependencyReports.assessment``.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from typing import Any

MAX_UNASSESSED_ADVISORY_IDS = 100
MAX_ADVISORY_ID_LENGTH = 240


def _valid_candidate_id(vuln_id: object) -> bool:
    return (
        isinstance(vuln_id, str)
        and bool(vuln_id.strip())
        and len(vuln_id) <= MAX_ADVISORY_ID_LENGTH
        and not any(unicodedata.category(ch) == "Cc" for ch in vuln_id)
    )


_UNSET: Any = object()


def assessment(
    query_complete: bool,
    detail_complete: bool,
    unassessed_ids: Iterable[str] = (),
    unassessed_count: int = _UNSET,
) -> dict[str, Any]:
    """Build a ``DependencyAssessmentDto`` dict, bounding candidates and enforcing BootUI's invariants."""
    distinct = list(dict.fromkeys(unassessed_ids))
    preview = [vuln_id for vuln_id in distinct if _valid_candidate_id(vuln_id)][:MAX_UNASSESSED_ADVISORY_IDS]
    explicit_count = unassessed_count is not _UNSET
    count = unassessed_count if explicit_count else len(distinct)
    detail_assessment_complete = detail_complete if explicit_count else (detail_complete and not distinct)
    if detail_assessment_complete and not query_complete:
        raise ValueError("Detail assessment requires a complete query")
    if count < len(preview) or (detail_assessment_complete and (count > 0 or bool(preview))):
        raise ValueError("Unassessed advisory candidates require incomplete detail assessment")
    return {
        "queryComplete": query_complete,
        "detailAssessmentComplete": detail_assessment_complete,
        "unassessedAdvisoryIds": preview,
        "unassessedAdvisoryCount": count,
    }
