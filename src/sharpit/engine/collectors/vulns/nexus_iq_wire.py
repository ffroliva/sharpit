"""Reads Sonatype Nexus IQ's JSON (the parsing half of BootUI ``NexusIqVulnerabilityProvider``). No I/O.

PyPI adaptations: a component is asked for by its ``pkg:pypi/`` package URL, and an answer counts only when each entry
names the package that was asked for at its position. Sonatype asks for the ``extension`` in a package URL, for more
precise results. The package URL has none, because an installed package does not say which distribution file it came
from; a package that Nexus IQ does not recognize without it makes the scan partial.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import quote

from sharpit.engine.collectors.vulns.cvss import score_vector, severity_for
from sharpit.engine.collectors.vulns.interpreter import Finding, fix_available, order_aliases, order_fixed_versions
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.provider_support import (
    Coordinate,
    as_object,
    coordinate,
    number_field,
    pypi_package,
    text_field,
)

_MATCHED = ("exact", "similar")
_ANOTHER_PACKAGE = ("", "")  # equals no package
_REMEDIATION_TYPES = frozenset(
    {
        "recommended-non-breaking-with-dependencies",
        "recommended-non-breaking",
        "next-no-violations-with-dependencies",
        "next-no-violations",
        "next-non-failing-with-dependencies",
        "next-non-failing",
    }
)
_APPLICATION_ID = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_THREAT_CATEGORIES = {
    "critical": "CRITICAL",
    "severe": "HIGH",
    "high": "HIGH",
    "moderate": "MEDIUM",
    "medium": "MEDIUM",
    "low": "LOW",
    "none": "NONE",
}
_MAX_ALIASES = 20
_MAX_RAW_ALIASES = 500
_MAX_REFERENCES = 20


class UnexpectedAnswer(Exception):
    """Valid JSON that does not answer the request; ``str()`` is a fixed text."""


@dataclass(frozen=True)
class Issue:
    reference: str
    score: float | None
    url: str | None
    threat_category: str | None


@dataclass(frozen=True)
class Component:
    """``known``: Nexus IQ recognized the package; ``complete``: its security data could be read in full."""

    issues: tuple[Issue, ...]
    known: bool
    complete: bool


@dataclass(frozen=True)
class Detail:
    summary: str | None
    text: str | None
    score: float | None
    cvss_version: str | None
    aliases: tuple[str, ...]
    references: tuple[str, ...]


def package_url(package: Package) -> str:
    return f"pkg:pypi/{quote(package.name, safe='')}@{quote(package.version, safe='')}"


def read_components(answer: dict[str, Any], asked: Sequence[Coordinate]) -> list[Component | None]:
    """One component for each of ``asked``, or None where the entry is for another package. BootUI compares the count
    only: a list in another order would give a package the security data of another one."""
    entries = answer.get("componentDetails")
    if not isinstance(entries, list):
        raise UnexpectedAnswer("Sonatype Nexus IQ response did not contain a componentDetails array.")
    details = cast("list[Any]", entries)
    if len(details) != len(asked):
        raise UnexpectedAnswer(
            f"Sonatype Nexus IQ returned {len(details)} componentDetails entries for {len(asked)} requested components."
        )
    return [_component(as_object(entry), package) for entry, package in zip(details, asked, strict=True)]


def _component(entry: dict[str, Any], asked: Coordinate) -> Component | None:
    known = (text_field(entry, "matchState") or "").lower() in _MATCHED
    listed = as_object(entry.get("securityData")).get("securityIssues")
    issues = list(map(as_object, cast("list[Any]", listed))) if isinstance(listed, list) else []
    named = _returned_package(as_object(entry.get("component")))
    returned = coordinate(*named) if named is not None else None
    # an entry may leave its package out only when it says nothing about it either
    nameless = returned is None and bool(entry) and not known and not issues
    if returned != asked and not nameless:
        return None
    readable: dict[str, Issue] = {}
    unreadable = known and not isinstance(listed, list)
    for issue in issues:
        reference = text_field(issue, "reference")
        if reference is None:  # BootUI skips it, and the package could look clean
            unreadable = True
        elif reference not in readable:
            score, url = number_field(issue, "severity", 10.0), text_field(issue, "url")
            readable[reference] = Issue(reference, score, url, text_field(issue, "threatCategory"))
    return Component(tuple(readable.values()), known, not unreadable)


def _returned_package(component: dict[str, Any]) -> tuple[str, str] | None:
    """The name and version of the package that ``component`` names, or None when it names none."""
    purl = text_field(component, "packageUrl")
    if purl is not None:
        return pypi_package(purl) or _ANOTHER_PACKAGE
    identifier = as_object(component.get("componentIdentifier"))
    if not identifier:
        return None
    coordinates = as_object(identifier.get("coordinates"))
    name, version = text_field(coordinates, "name"), text_field(coordinates, "version")
    if text_field(identifier, "format") != "pypi" or name is None or version is None:
        return _ANOTHER_PACKAGE
    return name, version


def read_detail(answer: dict[str, Any], reference: str) -> Detail | None:
    """None when ``answer`` is not about ``reference``: Nexus IQ answers with empty fields for an identifier it does
    not know, and for a request it takes for an anonymous one."""
    own = reference.casefold()
    identifier, listed = text_field(answer, "identifier"), answer.get("vulnIds")
    ids = [value for value in cast("list[Any]", listed) if isinstance(value, str)] if isinstance(listed, list) else []
    names = [name.strip() for name in (*ids, identifier or "") if name.strip()]
    aliases = [name for name in names if name.casefold() != own]
    if identifier is None or len(aliases) == len(names):
        return None
    advisories = answer.get("advisories")
    links = cast("list[Any]", advisories) if isinstance(advisories, list) else []
    urls = [text_field(answer, "vulnerabilityLink"), *(text_field(as_object(link), "url") for link in links)]
    score, cvss_version = _score(answer)
    return Detail(
        summary=text_field(answer, "description"),
        text=_text(text_field(answer, "explanationMarkdown"), text_field(answer, "recommendationMarkdown")),
        score=score,
        cvss_version=cvss_version,
        aliases=tuple(aliases),
        references=_web_addresses(urls),
    )


def _text(explanation: str | None, recommendation: str | None) -> str | None:
    if explanation is None or recommendation is None:
        return explanation or recommendation
    return f"{explanation}\n\nRecommendation:\n{recommendation}"


def _score(answer: dict[str, Any]) -> tuple[float | None, str | None]:
    """BootUI ``selectBestVector``: the highest CVSS 4 vector, else the highest CVSS 3 one, else the main number, whose
    CVSS version is unknown."""
    main, others = as_object(answer.get("mainSeverity")), answer.get("severityScores")
    listed = list(map(as_object, cast("list[Any]", others))) if isinstance(others, list) else []
    vectors = [text_field(item, "vector") for item in (main, *listed)]
    vectors.append(text_field(as_object(answer.get("customData")), "cvssVector"))
    scored = [found for vector in dict.fromkeys(vectors) if (found := score_vector(vector)) is not None]
    if not scored:
        return number_field(main, "score", 10.0), None
    return max(scored, key=lambda found: (found[1] == "4.0", found[0]))


def _web_addresses(urls: Sequence[str | None]) -> tuple[str, ...]:
    web = (url for url in urls if url is not None and url.lower().startswith(("https://", "http://")))
    return tuple(dict.fromkeys(web))[:_MAX_REFERENCES]


def read_application(answer: dict[str, Any], public_id: str) -> str | None:
    """The internal id of the application, or None when there is none. BootUI takes the first entry that fits, also
    one without a public id: the versions could come from the policies of another application."""
    listed = answer.get("applications")
    if not isinstance(listed, list):
        raise UnexpectedAnswer("Sonatype Nexus IQ response did not contain an applications array.")
    applications = [as_object(entry) for entry in cast("list[Any]", listed)]
    if not applications:
        return None
    ids = [text_field(entry, "id") or "" for entry in applications if text_field(entry, "publicId") == public_id]
    if len(ids) != 1 or not _APPLICATION_ID.fullmatch(ids[0]):
        raise UnexpectedAnswer(
            "Sonatype Nexus IQ did not return exactly one usable application with the configured id."
        )
    return ids[0]


def read_remediation(answer: dict[str, Any], name: str, installed: str) -> list[str]:
    """The suggested versions of the package that are newer than the installed one. BootUI keeps every other version,
    but Nexus IQ can suggest the installed one or, when a release was withdrawn, an older one."""
    listed = as_object(answer.get("remediation")).get("versionChanges")
    if not isinstance(listed, list):
        raise UnexpectedAnswer("Sonatype Nexus IQ response did not contain a versionChanges array.")
    own = coordinate(name, installed)[0]
    versions: list[str] = []
    for change in map(as_object, cast("list[Any]", listed)):
        if text_field(change, "type") not in _REMEDIATION_TYPES:
            continue
        named = _returned_package(as_object(as_object(change.get("data")).get("component")))
        if named is not None and coordinate(*named)[0] == own and fix_available(installed, [named[1]]):
            versions.append(named[1])
    return order_fixed_versions(versions)


def to_finding(issue: Issue, detail: Detail | None, fixed_versions: Sequence[str] = ()) -> Finding:
    """BootUI ``toVulnerabilityDto``; without a detail, what the component answer says about the issue."""
    found = detail if detail is not None else Detail(None, None, None, None, (), ())
    score = issue.score if found.score is None else found.score
    severity = severity_for(score)
    if severity == "UNKNOWN":
        severity = _THREAT_CATEGORIES.get((issue.threat_category or "").lower(), "UNKNOWN")
    return Finding(
        id=issue.reference,
        summary=found.summary or issue.reference,
        details=found.text,
        severity=severity,
        score=score,
        cvss_version=found.cvss_version,
        aliases=order_aliases(found.aliases, _MAX_ALIASES),
        references=list(_web_addresses((issue.url, *found.references))),
        fixed_versions=list(fixed_versions),
        fix_available=bool(fixed_versions),
        raw_aliases=tuple(order_aliases(found.aliases, _MAX_RAW_ALIASES)),
    )
