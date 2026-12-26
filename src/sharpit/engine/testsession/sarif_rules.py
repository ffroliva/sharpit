"""The rules of the SARIF driver: name, short text, level, tags and classification (BootUI ``CiSarif.rule``)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from sharpit.engine.advisors.rules import severity_rank

LEVELS = {"CRITICAL": "error", "HIGH": "error", "MEDIUM": "warning", "LOW": "note", "INFO": "note"}
SECURITY_ADVISOR = "security"
# GitHub code scanning's bands: critical over 9.0, high 7.0 to 8.9, medium 4.0 to 6.9, low under 4; INFO has none
_SECURITY_SEVERITY = {"CRITICAL": "9.5", "HIGH": "8.0", "MEDIUM": "5.5", "LOW": "2.0"}


class Classification(NamedTuple):
    """A runtime observation's source, weakness classes and OWASP Top 10 (2021) category."""

    source: str
    cwe: tuple[str, ...]
    owasp: str


# BootUI classifies runtime observations only: an advisor rule has no CWE or OWASP label there, and none is made up here
_CLASSIFIED = {"request-input-in-sink": Classification("security-sinks", ("CWE-74",), "A03:2021-Injection")}
_OBSERVATION = (
    "A runtime observation selected for the gate, not proof of an exploitable vulnerability. CWE and OWASP labels "
    "identify related weakness categories, not a confirmed diagnosis. The error level expresses the gate, not a "
    "measured security severity."
)


def _advisor_rule(rule_id: str, advisor: str, severity: str) -> dict[str, Any]:
    properties: dict[str, Any] = {"tags": [advisor]}
    if advisor == SECURITY_ADVISOR and severity in _SECURITY_SEVERITY:
        properties["security-severity"] = _SECURITY_SEVERITY[severity]
    return {
        "id": rule_id,
        "name": rule_id,
        "shortDescription": {"text": f"sharpit {advisor} rule {rule_id}"},
        "defaultConfiguration": {"level": LEVELS[severity]},
        "properties": properties,
    }


def _observation_rule(kind: str, known: Classification) -> dict[str, Any]:
    tags = [known.source, "security", *(f"external/cwe/{cwe.lower()}" for cwe in known.cwe)]
    tags.append(f"external/owasp/owasp-{known.owasp[:3].lower()}")
    return {
        "id": kind,
        "name": kind,
        "shortDescription": {"text": f"sharpit {known.source} observation {kind}"},
        "fullDescription": {"text": _OBSERVATION},
        "defaultConfiguration": {"level": "error"},
        "properties": {
            "tags": tags,
            "evidence": "runtime-observation",
            "cwe": list(known.cwe),
            "owasp": [known.owasp],
        },
    }


def rules_of(findings: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each rule once, by id, at the level of its most severe finding (an accepted finding is INFO)."""
    worst: dict[str, Mapping[str, Any]] = {}
    for finding in findings:
        known = worst.get(finding["ruleId"])
        if known is None or severity_rank(finding["severity"]) < severity_rank(known["severity"]):
            worst[finding["ruleId"]] = finding
    return [
        _observation_rule(rule_id, _CLASSIFIED[rule_id])
        if rule_id in _CLASSIFIED
        else _advisor_rule(rule_id, finding["advisor"], finding["severity"])
        for rule_id, finding in sorted(worst.items())
    ]
