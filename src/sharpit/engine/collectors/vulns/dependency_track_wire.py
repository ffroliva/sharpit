"""Reads Dependency-Track's JSON (the parsing half of BootUI ``DependencyTrackVulnerabilityProvider``). No I/O.

PyPI adaptations: a component is matched by its ``pkg:pypi/`` package URL, or by name and version when it has none.
Names are compared in their PEP 503 form and versions by PEP 440 on both sides, because the server keeps the spelling of
an upload in ``name`` and rewrites the package URL by its own rules (``zope.interface``, ``foo--bar``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote

from packaging.utils import canonicalize_name, canonicalize_version

from sharpit.engine.collectors.vulns.cvss import parse_cvss, severity_for
from sharpit.engine.collectors.vulns.interpreter import Finding, order_aliases
from sharpit.engine.collectors.vulns.osv import text_field as raw_text_field

Coordinate = tuple[str, str]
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


def text_field(node: dict[str, Any], key: str) -> str | None:
    """BootUI ``text``: a non-blank string without the space around it, else None."""
    value = raw_text_field(node, key)
    return None if value is None else value.strip()


def coordinate(name: str, version: str) -> Coordinate:
    try:
        return canonicalize_name(name), canonicalize_version(version)
    except ValueError:  # a number with more digits than Python converts
        return canonicalize_name(name), version


def component_coordinate(component: dict[str, Any]) -> Coordinate | None:
    """None for a component that is no PyPI package."""
    purl = text_field(component, "purl")
    if purl is not None:
        return _pypi_coordinate(purl)
    name, version = text_field(component, "name"), text_field(component, "version")
    if name is None or version is None or text_field(component, "group") is not None:
        return None
    return coordinate(name, version)


def _pypi_coordinate(purl: str) -> Coordinate | None:
    """BootUI ``PackageUrls.mavenCoordinates``, for PyPI: no namespace, no qualifiers, no subpath."""
    if not purl.lower().startswith(_PYPI):
        return None
    path = purl[len(_PYPI) :].partition("#")[0].partition("?")[0]
    raw_name, _, raw_version = path.rpartition("@")
    name, version = unquote(raw_name).strip(), unquote(raw_version).strip()
    if not name or "/" in name or not version:
        return None
    return coordinate(name, version)


def as_object(value: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def read_findings(items: list[Any], include_suppressed: bool, limit: int) -> Findings:
    by_package: dict[Coordinate, dict[str, Finding]] = {}
    complete, count = True, 0
    # an active finding wins over a suppressed one of the same advisory, and the limit drops suppressed ones first
    for finding in sorted(map(as_object, items), key=_suppressed):
        if _suppressed(finding) and not include_suppressed:
            continue
        component = as_object(finding.get("component"))
        key = component_coordinate(component)
        vuln_id = text_field(as_object(finding.get("vulnerability")), "vulnId")
        if not component or (key is not None and vuln_id is None):
            complete = False  # BootUI skips it, and its package would look clean
        if key is None or vuln_id is None:
            continue
        known = by_package.setdefault(key, {})
        if vuln_id in known:  # two components that are one package
            continue
        if count >= limit:
            return Findings(by_package, complete, True)
        known[vuln_id] = _finding(finding, vuln_id)
        count += 1
    return Findings(by_package, complete, False)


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
        epss_score=_number(vulnerability, "epssScore", 1.0),
        epss_percentile=_number(vulnerability, "epssPercentile", 1.0),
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
    values: list[Any] = [alternate]
    for alias in reversed(cast("list[Any]", raw) if isinstance(raw, list) else []):
        values[:0] = [as_object(alias).get(field) for field in _ALIAS_FIELDS] if isinstance(alias, dict) else [alias]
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
    score = _number(vulnerability, "cvssV4Score", 10.0)
    return (_number(vulnerability, "cvssV3BaseScore", 10.0) if score is None else score), None


def _severity(label: str | None, score: float | None) -> str:
    severity = (label or "").upper()
    if severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
        return severity
    return "NONE" if severity == "INFO" else severity_for(score)


def _number(node: dict[str, Any], field: str, highest: float) -> float | None:
    """A finite number from 0 to ``highest``, also when it is sent as a text."""
    value = node.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and 0.0 <= number <= highest else None


def _first_line(text: str | None) -> str | None:
    line = (text or "").partition("\n")[0].strip()
    return f"{line[:_MAX_SUMMARY]}..." if len(line) > _MAX_SUMMARY else line or None
