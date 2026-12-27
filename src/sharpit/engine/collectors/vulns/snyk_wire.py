"""Reads Snyk's answers about the issues of one package (the parsing half of BootUI ``SnykVulnerabilityProvider``).
No I/O.

An answer names its package in ``meta`` and in the coordinates of each issue. What is about another package is never
used, and an answer that names none and lists no issue is not taken for a clean package.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from sharpit.engine.collectors.vulns.cvss import score_vector, severity_for
from sharpit.engine.collectors.vulns.interpreter import (
    MAX_ALIASES,
    MAX_RAW_ALIASES,
    Finding,
    fix_available,
    order_aliases,
    order_fixed_versions,
)
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider_support import (
    Coordinate,
    as_object,
    coordinate,
    number_field,
    objects,
    pypi_coordinate,
    text_field,
    web_addresses,
)

_ANOTHER_PACKAGE = ("", "")  # equals no package
_LEVELS = {
    "critical": "CRITICAL",
    "high": "HIGH",
    "medium": "MEDIUM",
    "moderate": "MEDIUM",
    "low": "LOW",
    "info": "NONE",
    "none": "NONE",
}


@dataclass(frozen=True)
class Page:
    """``known``: the answer names the requested package; ``complete``: each issue could be read and is about it."""

    findings: list[Finding]
    known: bool
    complete: bool
    next_link: str | None


def package_url(package: Package) -> str:
    """The name as the package URL specification writes it for PyPI: lower case, ``_`` as ``-``, dots kept."""
    raw = (package.raw_name or package.name).strip()
    return f"pkg:pypi/{raw.lower().replace('_', '-')}@{package.version}"


def read_page(answer: dict[str, Any], package: Package) -> Page | None:
    """None for an answer without a list of issues, with errors, or about another package."""
    own = coordinate(package.name, package.version)
    meta = as_object(answer.get("meta"))
    named = _coordinate(as_object(meta.get("package")))
    if not isinstance(answer.get("data"), list) or answer.get("errors") or named not in (None, own):
        return None
    findings: list[Finding] = []
    issues = objects(answer["data"])
    for issue in issues:
        attributes = as_object(issue.get("attributes"))
        coordinates = [(item, _named(item)) for item in objects(attributes.get("coordinates"))]
        about_it = [item for item, names in coordinates if not names or own in names]
        issue_id = text_field(issue, "id") or text_field(attributes, "key")
        if issue_id is not None and (about_it or not coordinates):
            findings.append(_finding(issue_id, attributes, about_it, package.version))
    found = as_object(as_object(meta.get("match")).get("details")).get("name_version") is not False
    known = found and (named == own or bool(findings))
    return Page(findings, known, len(findings) == len(issues), _next_link(answer))


def _next_link(answer: dict[str, Any]) -> str | None:
    """None when no next page is announced, the link text when readable, or '' when present and unreadable."""
    links = answer.get("links")
    if links is None:
        return None
    if not isinstance(links, dict):
        return ""
    link = cast("dict[str, Any]", links).get("next")
    if link is None:
        return None
    if isinstance(link, str):
        return link.strip()
    return text_field(cast("dict[str, Any]", link), "href") or "" if isinstance(link, dict) else ""


def _coordinate(package: dict[str, Any]) -> Coordinate | None:
    """The package that a JSON package object names, or None when it names none."""
    purl, name = text_field(package, "url"), text_field(package, "name")
    if purl is not None:
        return pypi_coordinate(purl) or _ANOTHER_PACKAGE
    if name is None:
        return None
    version = text_field(package, "version")
    ecosystem = text_field(package, "type") or "pypi"
    return coordinate(name, version) if version is not None and ecosystem == "pypi" else _ANOTHER_PACKAGE


def _named(item: dict[str, Any]) -> set[Coordinate]:
    listed = (_coordinate(as_object(entry.get("package"))) for entry in objects(item.get("representations")))
    return {named for named in listed if named is not None}


def next_query(link: str, base_uri: str, path: str) -> Mapping[str, str] | None:
    """The query of the next page, or None when ``link`` leads to another place than ``path`` below ``base_uri``.

    Only the query of a link is used, so no answer can choose where the token is sent. Snyk writes the path from its
    REST root (``/orgs/...``); one from the host (``/rest/orgs/...``) is read as well.
    """
    base = urlsplit(base_uri)
    try:
        parts = urlsplit(link)
    except ValueError:
        return None
    own = {base.path + path}
    if not parts.scheme and not parts.netloc:
        own.add(path)
    elif (parts.scheme, parts.netloc.lower()) != (base.scheme, base.netloc.lower()):
        return None
    if not any(_same_path(parts.path, candidate) for candidate in own):
        return None
    return dict(parse_qsl(parts.query, keep_blank_values=True)) or None


def _same_path(actual: str, expected: str) -> bool:
    """Path equality with percent-decoding, comparing only the organization UUID without regard to case."""
    left, right = unquote(actual), unquote(expected)
    if left == right:
        return True
    prefix, sep, tail = right.rpartition("/orgs/")
    if not sep or not left.startswith(prefix + sep):
        return False
    left_org, _, left_rest = left[len(prefix) + len(sep) :].partition("/")
    right_org, _, right_rest = tail.partition("/")
    return left_org.casefold() == right_org.casefold() and left_rest == right_rest


def _finding(issue_id: str, attributes: dict[str, Any], coordinates: list[dict[str, Any]], installed: str) -> Finding:
    """BootUI ``parseIssue``."""
    problems = objects(attributes.get("problems"))
    aliases = [alias for problem in problems if (alias := _alias(problem, issue_id)) is not None]
    page = f"https://security.snyk.io/vuln/{quote(issue_id, safe='')}" if issue_id.startswith("SNYK-") else None
    linked = [*problems, *objects(as_object(attributes.get("slots")).get("references"))]
    score, cvss_version = _score(objects(attributes.get("severities")))
    level = (text_field(attributes, "effective_severity_level") or "").lower()
    fixed = _fixed_versions(coordinates, installed)
    return Finding(
        id=issue_id,
        summary=text_field(attributes, "title") or issue_id,
        details=text_field(attributes, "description"),
        severity=_LEVELS.get(level) or severity_for(score),
        score=score,
        cvss_version=cvss_version,
        aliases=order_aliases(aliases, MAX_ALIASES),
        references=list(web_addresses([page, *(text_field(item, "url") for item in linked)])),
        fixed_versions=fixed,
        fix_available=bool(fixed),
        raw_aliases=tuple(order_aliases(aliases, MAX_RAW_ALIASES)),
    )


def _alias(problem: dict[str, Any], issue_id: str) -> str | None:
    """The identifier, unless it is the issue's own or names a weakness (CWE)."""
    alias, source = text_field(problem, "id"), text_field(problem, "source") or ""
    if alias is None or alias.casefold() == issue_id.casefold():
        return None
    return None if alias.upper().startswith("CWE-") or source.upper() == "CWE" else alias


def _score(severities: list[dict[str, Any]]) -> tuple[float | None, str | None]:
    """BootUI ``selectSeverity``: a CVSS 4 vector before a CVSS 3 one, a primary before a secondary one, then the
    highest; without a vector the primary number, else the first, whose CVSS version is unknown."""
    primary_first = sorted(severities, key=_is_secondary)
    vectors = ((score_vector(text_field(item, "vector")), not _is_secondary(item)) for item in severities)
    scored = [(found, primary) for found, primary in vectors if found is not None]
    if scored:
        return max(scored, key=lambda entry: (entry[0][1] == "4.0", entry[1], entry[0][0]))[0]
    numbers = (number_field(item, "score", 10.0) for item in primary_first)
    return next((number for number in numbers if number is not None), None), None


def _is_secondary(severity: dict[str, Any]) -> bool:
    return (text_field(severity, "type") or "").lower() != "primary"


def _fixed_versions(coordinates: list[dict[str, Any]], installed: str) -> list[str]:
    """BootUI ``extractFixedVersions``, without the versions that are not newer than the installed one."""
    remedies = (remedy for item in coordinates for remedy in objects(item.get("remedies")))
    texts = (text_field(as_object(remedy.get("details")), "upgrade_package") or "" for remedy in remedies)
    versions = (version.strip() for text in texts for version in text.split(","))
    return order_fixed_versions(version for version in versions if fix_available(installed, [version]))
