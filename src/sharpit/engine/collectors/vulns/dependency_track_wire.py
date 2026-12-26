"""Reads Dependency-Track's JSON (the parsing half of BootUI ``DependencyTrackVulnerabilityProvider``). No I/O.

PyPI adaptations: a component is matched by its ``pkg:pypi/`` package URL, or by name and version when that URL is
missing or has no version. The package URL of another ecosystem never matches.
Names are compared in their PEP 503 form and versions by PEP 440 on both sides, because the server keeps the spelling of
an upload in ``name`` and rewrites the package URL by its own rules (``zope.interface``, ``foo--bar``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote

from sharpit.engine.collectors.vulns.cvss import parse_cvss, severity_for
from sharpit.engine.collectors.vulns.interpreter import Finding, order_aliases
from sharpit.engine.collectors.vulns.provider_support import (
    Coordinate,
    as_object,
    coordinate,
    number_field,
    text_field,
)

_PYPI = "pkg:pypi/"
_URL = re.compile(r"https?://[^\s)\]>\"']+")
_ALIAS_FIELDS = ("cveId", "ghsaId", "sonatypeId", "osvId", "snykId", "vulnDbId")
_STATES = ("EXPLOITABLE", "IN_TRIAGE", "FALSE_POSITIVE", "NOT_AFFECTED", "RESOLVED", "NOT_SET")
_MAX_ALIASES = 20
_MAX_RAW_ALIASES = 500
_MAX_REFERENCES = 20
_MAX_SUMMARY = 200


@dataclass(frozen=True)
class Findings:
    """``complete``: every finding of the answer could be read; ``capped``: the advisory limit left some out."""

    by_package: dict[Coordinate, dict[str, Finding]]
    complete: bool
    capped: bool


def component_coordinate(component: dict[str, Any]) -> Coordinate | None:
    """None for a component that is no PyPI package, or has no version."""
    if _of_another_ecosystem(component):
        return None
    purl = text_field(component, "purl") or ""
    if purl.lower().startswith(_PYPI):
        parsed = _pypi_coordinate(purl)
        if parsed is not None:
            return parsed
    name, version = text_field(component, "name"), text_field(component, "version")
    if name is None or version is None or text_field(component, "group") is not None:
        return None
    return coordinate(name, version)


def _of_another_ecosystem(component: dict[str, Any]) -> bool:
    purl = (text_field(component, "purl") or "").lower()
    if purl.startswith("pkg:"):
        return not purl.startswith(_PYPI)
    return text_field(component, "group") is not None


def _pypi_coordinate(purl: str) -> Coordinate | None:
    """BootUI ``PackageUrls.mavenCoordinates``, for PyPI: no qualifiers, no subpath; None without a name or a version.

    A namespace stays in the name, which then equals no package.
    """
    path = purl[len(_PYPI) :].partition("#")[0].partition("?")[0]
    raw_name, _, raw_version = path.rpartition("@")
    name, version = unquote(raw_name).strip(), unquote(raw_version).strip()
    return coordinate(name, version) if name and version else None


def read_findings(pages: Iterable[list[Any]], include_suppressed: bool, limit: int) -> Findings:
    """The findings of ``pages`` by package; no further page is asked for once ``limit`` findings are read."""
    by_package: dict[Coordinate, dict[str, Finding]] = {}
    muted: set[tuple[Coordinate, str]] = set()
    complete, count = True, 0
    for finding in _active_first(pages, include_suppressed):
        component = as_object(finding.get("component"))
        key = component_coordinate(component)
        vuln_id = text_field(as_object(finding.get("vulnerability")), "vulnId")
        if key is None or vuln_id is None:
            # BootUI skips it, and its package would look clean
            complete = complete and _of_another_ecosystem(component)
            continue
        known = by_package.setdefault(key, {})
        if vuln_id not in known:
            if count >= limit:
                return Findings(by_package, complete, True)
            count += 1
        elif (key, vuln_id) not in muted:  # two components that are one package
            continue
        known[vuln_id] = _finding(finding, vuln_id)
        (muted.add if _suppressed(finding) else muted.discard)((key, vuln_id))
    return Findings(by_package, complete, False)


def _active_first(pages: Iterable[list[Any]], include_suppressed: bool) -> Iterator[dict[str, Any]]:
    """In each page the active findings come first, so that the limit leaves out suppressed ones before them."""
    for page in pages:
        for finding in sorted(map(as_object, page), key=_suppressed):
            if include_suppressed or not _suppressed(finding):
                yield finding


def _suppressed(finding: dict[str, Any]) -> bool:
    return as_object(finding.get("analysis")).get("isSuppressed") is True


def _finding(finding: dict[str, Any], vuln_id: str) -> Finding:
    vulnerability, attribution = as_object(finding.get("vulnerability")), as_object(finding.get("attribution"))
    description = text_field(vulnerability, "description")
    summary = text_field(vulnerability, "title") or text_field(vulnerability, "subtitle")
    aliases = _aliases(vulnerability.get("aliases"), text_field(attribution, "alternateIdentifier"), vuln_id)
    score, cvss_version = _score(vulnerability)
    return Finding(
        id=vuln_id,
        summary=summary or _first_line(description) or vuln_id,
        details=_details(finding, description, text_field(vulnerability, "recommendation")),
        severity=_severity(text_field(vulnerability, "severity"), score),
        score=score,
        cvss_version=cvss_version,
        aliases=order_aliases(aliases, _MAX_ALIASES),
        references=_references(text_field(vulnerability, "references"), text_field(attribution, "referenceUrl")),
        fixed_versions=[],
        fix_available=False,
        raw_aliases=tuple(order_aliases(aliases, _MAX_RAW_ALIASES)),
        epss_score=number_field(vulnerability, "epssScore", 1.0),
        epss_percentile=number_field(vulnerability, "epssPercentile", 1.0),
    )


def _details(finding: dict[str, Any], description: str | None, recommendation: str | None) -> str | None:
    state = text_field(as_object(finding.get("analysis")), "state")
    if state is not None and state not in _STATES:
        state = "unknown"
    parts: list[str] = []
    if _suppressed(finding):
        parts.append(f"[Suppressed in Dependency-Track{'' if state is None else f': {state}'}]")
    elif state is not None:
        parts.append(f"Dependency-Track analysis: {state}")
    if description is not None:
        parts.append(description)
    if recommendation is not None:
        parts.append(f"Recommendation:\n{recommendation}")
    return "\n\n".join(parts) or None


def _aliases(raw: Any, alternate: str | None, vuln_id: str) -> list[str]:
    values: list[Any] = []
    for alias in cast("list[Any]", raw) if isinstance(raw, list) else []:
        values.extend(map(as_object(alias).get, _ALIAS_FIELDS) if isinstance(alias, dict) else [alias])
    values.append(alternate)
    own = vuln_id.casefold()
    return [value for value in values if isinstance(value, str) and value.strip().casefold() != own]


def _references(text: str | None, attribution: str | None) -> list[str]:
    first = [attribution] if attribution is not None and attribution.startswith("http") else []
    urls: Iterable[str] = (match.group() for match in _URL.finditer(text or ""))
    distinct: dict[str, None] = dict.fromkeys(first)
    for url in urls:
        if len(distinct) >= _MAX_REFERENCES:
            break
        distinct[url] = None
    return list(distinct)


def _score(vulnerability: dict[str, Any]) -> tuple[float | None, str | None]:
    """The score of the CVSS 4 vector, else the CVSS 3 one, else the server's number, whose CVSS version is unknown."""
    for field in ("cvssV4Vector", "cvssV3Vector"):
        vector = text_field(vulnerability, field) or ""
        scored = parse_cvss("CVSS_V4" if vector.startswith("CVSS:4.0/") else "CVSS_V3", vector)
        if scored is not None:
            return scored
    score = number_field(vulnerability, "cvssV4Score", 10.0)
    return (number_field(vulnerability, "cvssV3BaseScore", 10.0) if score is None else score), None


def _severity(label: str | None, score: float | None) -> str:
    severity = (label or "").upper()
    if severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
        return severity
    return "NONE" if severity == "INFO" else severity_for(score)


def _first_line(text: str | None) -> str | None:
    line = (text or "").partition("\n")[0].strip()
    return f"{line[:_MAX_SUMMARY]}..." if len(line) > _MAX_SUMMARY else line or None
