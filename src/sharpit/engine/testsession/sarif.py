"""The SARIF 2.1.0 writer (``--sharpit-sarif PATH``): one SARIF log read from the ``sharpit-report/1`` dict.

Every text goes through the report masker again, even though the sink masked it once: SARIF is uploaded to code
hosts, so a finding message is never trusted to be clean. A finding's file location, when it has one, becomes a
``%SRCROOT%``-relative POSIX URI; a path that is absolute, has a drive or scheme, or climbs out with ``..`` loses its
location and keeps the finding, and so does a path the masker changed. A finding without a file location carries
its target as a logical location.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from sharpit.engine.advisors.findings import assessed_in_part
from sharpit.engine.masking import Masker
from sharpit.engine.outgoing import outgoing
from sharpit.engine.testsession.files import write_text
from sharpit.engine.testsession.outcome import unchecked_advisors
from sharpit.engine.testsession.report import gate_verdict, json_text
from sharpit.engine.testsession.sarif_rules import LEVELS, rules_of

SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
# notification descriptor ids: sharpit names, pending a shape agreed with BootUI (jdubois/boot-ui#1794)
NOT_CHECKED = "SHARPIT-ADVISOR-NOT-CHECKED"
PARTIAL = "SHARPIT-ADVISOR-PARTIAL"
RUNTIME_COVERAGE = "SHARPIT-RUNTIME-COVERAGE"
BASELINE_INCONCLUSIVE = "SHARPIT-BASELINE-INCONCLUSIVE"
BASELINE_UNUSABLE = "SHARPIT-BASELINE-UNUSABLE"
RUNTIME_GATE_NOT_ASSESSED = "SHARPIT-RUNTIME-GATE-NOT-ASSESSED"
# the report's ``runtimeCoverage`` counts, by their BootUI names; ``requestsNotSampled`` is sharpit's own
COVERAGE_COUNTS = ("routesNotExercised", "checksNotRun", "eventsDropped", "requestsNotSampled")
RUNTIME_GATE_SOURCE = "security-sinks"
_NOT_RUN = frozenset({"UNKNOWN", "SKIPPED"})
_NO_PROOF = "having no finding from it is not proof there is none"
FINGERPRINT_KEY = (
    "sharpitFingerprint/v1"  # bump the suffix when the fingerprint algorithm changes, not when a rule's identities do
)
INFORMATION_URI = "https://github.com/ffroliva/sharpit"
SOURCE_ROOT = "%SRCROOT%"
_SCHEME_OR_DRIVE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def artifact_uri(path: str) -> str | None:
    """``path`` as a root-relative, percent-encoded POSIX URI, or None when it is empty or leaves the root."""
    posix = path.replace("\\", "/")
    if not posix or posix.startswith("/") or _SCHEME_OR_DRIVE.match(posix):
        return None
    parts = [part for part in posix.split("/") if part not in ("", ".")]
    if not parts or ".." in parts or _SCHEME_OR_DRIVE.match(parts[0]):  # "./C:/app.py" names a drive too
        return None
    try:
        return quote("/".join(parts), safe="/")
    except UnicodeEncodeError:  # a file name that is not valid text
        return None


def _text(masker: Masker, text: object) -> str:
    return masker.mask_text(str(text)) or ""


def _location(finding: Mapping[str, Any], masker: Masker) -> dict[str, Any]:
    location: dict[str, Any] = {}
    place = finding.get("location")
    if isinstance(place, Mapping):
        place = cast("Mapping[str, Any]", place)
        path = place.get("path")
        # a path masking changed names no real file: drop it rather than point at one that does not exist
        uri = artifact_uri(path) if isinstance(path, str) and _text(masker, path) == path else None
        if uri is not None:
            physical: dict[str, Any] = {"artifactLocation": {"uri": uri, "uriBaseId": SOURCE_ROOT}}
            line = place.get("line")
            if isinstance(line, int) and not isinstance(line, bool) and line >= 1:
                physical["region"] = {"startLine": line}
            location["physicalLocation"] = physical
    location["logicalLocations"] = [{"fullyQualifiedName": _text(masker, finding["target"])}]
    return location


def _result(finding: Mapping[str, Any], index: int, masker: Masker) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ruleId": finding["ruleId"],
        "ruleIndex": index,
        "level": LEVELS[finding["severity"]],
        "message": {"text": _text(masker, finding["message"])},
        "locations": [_location(finding, masker)],
        "partialFingerprints": {FINGERPRINT_KEY: finding["fingerprint"]},
        "properties": {
            "advisor": finding["advisor"],
            "severity": finding["severity"],
            "testNodeId": None if finding.get("testNodeId") is None else _text(masker, finding["testNodeId"]),
        },
    }
    if finding.get("reason"):
        result["properties"]["reason"] = _text(masker, finding["reason"])
    if finding.get("dismissed"):
        result["suppressions"] = [{"kind": "external", "justification": "dismissed in sharpit"}]
    elif finding.get("baselineState") == "existing":
        result["suppressions"] = [{"kind": "external", "justification": "accepted in the sharpit baseline"}]
    elif finding.get("reason"):
        result["suppressions"] = [{"kind": "inSource", "justification": _text(masker, finding["reason"])}]
    return result


def _reason(masker: Masker, reason: object) -> str | None:
    return None if reason is None else _text(masker, reason)


def _note(descriptor: str, text: str, level: str = "note") -> dict[str, Any]:
    # text is fixed wording around ids and an already-masked reason: masking the whole again can swallow its tail
    return {"level": level, "descriptor": {"id": descriptor}, "message": {"text": text}}


def _not_checked(data: Mapping[str, Any], masker: Masker) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``advisorsNotChecked`` in registry order, and a note for each one whose report entry says it could not run."""
    entries = {advisor["advisor"]: advisor for advisor in data["advisors"]}
    listed: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for advisor in unchecked_advisors(data):
        entry: Mapping[str, Any] = entries.get(advisor, {})
        status, reason = entry.get("status"), _reason(masker, entry.get("reason"))
        listed.append({"advisor": advisor, "status": status, "reason": reason})
        if status in _NOT_RUN:
            because = f": {reason}" if reason else ""
            text = f"advisor '{advisor}' did not check this run ({status}){because}; {_NO_PROOF}"
            notes.append(_note(NOT_CHECKED, text))
    return listed, notes


def _in_part(advisor: Mapping[str, Any]) -> bool:
    return advisor["status"] == "PARTIAL" or any(
        assessed_in_part(app["status"], app["reason"], app["evidence"]) for app in advisor["apps"]
    )


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _runtime_coverage(data: Mapping[str, Any]) -> tuple[dict[str, int | None], list[dict[str, Any]]]:
    """What the run did not exercise: null for a count nobody measured, and one note when a measured run has a gap."""
    measured: Mapping[str, Any] | None = data.get("runtimeCoverage")
    counts = {name: _count((measured or {}).get(name)) for name in COVERAGE_COUNTS}
    if measured is None or all(count == 0 for count in counts.values()):
        return counts, []
    listed = ", ".join(f"{name}={'unknown' if count is None else count}" for name, count in counts.items())
    text = (
        f"Runtime coverage recorded {listed}; having no finding from unexercised routes or skipped checks is not "
        "proof there is none."
    )
    return counts, [_note(RUNTIME_COVERAGE, text)]


def _baseline(data: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The comparison with the baseline in use, if any: null for a count a partial run cannot give."""
    baseline: Mapping[str, Any] | None = data.get("baseline")
    if baseline is None:
        return {}, []
    inconclusive = baseline["inconclusive"]
    summary = {
        "baselineSha256": baseline["sha256"],
        "new": baseline["new"],
        "present": baseline["existing"],
        "fixed": baseline["fixed"],
        "inconclusive": inconclusive,
    }
    if not inconclusive:
        return {"baseline": summary}, []
    text = (
        f"Baseline comparison marked {inconclusive} absent finding(s) as inconclusive because the run did not prove "
        "them fixed; they were not marked fixed."
    )
    return {"baseline": summary}, [_note(BASELINE_INCONCLUSIVE, text)]


def _runtime_gate(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The violations of the runtime gate as results, and a warning for each kind that was not assessed. Its texts are
    fixed words, counts, and call sites, which name code."""
    results: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for gate in data.get("runtimeGate", ()):
        kind, verdict = gate["kind"], gate_verdict(gate)
        if verdict == "NOT_ASSESSED":
            text = f"The runtime gate on {kind} was not assessed ({gate['reason']}); it did not pass."
            notes.append(_note(RUNTIME_GATE_NOT_ASSESSED, text, "warning"))
        elif verdict == "VIOLATION":
            text = (
                f"{kind}: recorded request input reached a sink unchanged in the assessed run (affected: "
                f"{gate['affected']}); the runtime gate fails on it. This observation is not proof of an exploitable "
                "vulnerability."
            )
            sites = [
                {"name": site.partition(":")[2], "fullyQualifiedName": site, "kind": "function"}
                for site in gate["callSites"]
            ]
            results.append(
                {
                    "ruleId": kind,
                    "level": "error",
                    "message": {"text": text},
                    "locations": [{"logicalLocations": [site]} for site in sites],
                    "properties": {"source": RUNTIME_GATE_SOURCE, "affected": gate["affected"], "meetsThreshold": True},
                }
            )
    return results, notes


def _coverage(data: Mapping[str, Any], masker: Masker) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The run properties naming what the run did not check, and the notes for this run's own gaps (#328)."""
    not_checked, notes = _not_checked(data, masker)
    in_part = [advisor["advisor"] for advisor in data["advisors"] if _in_part(advisor)]
    notes.extend(
        _note(PARTIAL, f"advisor '{advisor}' assessed the application in part; {_NO_PROOF}") for advisor in in_part
    )
    runtime, runtime_notes = _runtime_coverage(data)
    comparison, baseline_notes = _baseline(data)
    notes.extend(runtime_notes + baseline_notes)
    properties = {
        "advisorsNotChecked": not_checked,
        "advisorsAssessedInPart": in_part,
        "warnings": [_text(masker, warning) for warning in data["warnings"]],
        **runtime,
        **comparison,
    }
    return properties, notes


def to_sarif(data: Mapping[str, Any], masker: Masker, unusable_baselines: Sequence[str] = ()) -> dict[str, Any]:
    """One run: ``tool.driver`` names sharpit and each rule once; one result per finding, in report order.

    The run's properties and its one invocation carry what the run did not check; they add no result.
    ``unusable_baselines`` are the reasons why a baseline could not be read. The caller names them, because a declared
    secret can hold the words of such a reason, and ``data`` is masked.
    """
    findings: list[Mapping[str, Any]] = data["findings"]
    gated, gate_notes = _runtime_gate(data)
    observed = [{"ruleId": result["ruleId"], "advisor": RUNTIME_GATE_SOURCE, "severity": "HIGH"} for result in gated]
    rules = rules_of([*findings, *observed])
    index = {rule["id"]: place for place, rule in enumerate(rules)}
    driver = {
        "name": "sharpit",
        "version": data["tool"]["version"],
        "informationUri": INFORMATION_URI,
        "rules": rules,
    }
    properties, notes = _coverage(data, masker)
    unusable = [
        _note(BASELINE_UNUSABLE, f"{_text(masker, reason)}; no finding was compared with it.", "error")
        for reason in dict.fromkeys(unusable_baselines)
    ]
    if "runtimeGate" in data:
        properties["runtimeGate"] = data["runtimeGate"]
    run = {
        "tool": {"driver": driver},
        # The gaps of a completed run are notes. What the run was told to do and could not is a failed execution
        "invocations": [
            {
                "executionSuccessful": not (gate_notes or unusable),
                "toolExecutionNotifications": [*notes, *unusable, *gate_notes],
            }
        ],
        "results": [
            *(_result(finding, index[finding["ruleId"]], masker) for finding in findings),
            *({**result, "ruleIndex": index[result["ruleId"]]} for result in gated),
        ],
        "properties": properties,
    }
    return {"$schema": SCHEMA_URI, "version": "2.1.0", "runs": [run]}


def write_sarif(path: Path, data: Mapping[str, Any], masker: Masker, unusable_baselines: Sequence[str] = ()) -> None:
    """One whole file, never through a symbolic link (the xdist controller alone calls it, from ``write_report``)."""
    write_text(path, json_text(outgoing(to_sarif(data, masker, unusable_baselines), masker)))
