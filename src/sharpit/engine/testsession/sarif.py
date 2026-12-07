"""The SARIF 2.1.0 writer (``--sharpit-sarif PATH``): one SARIF log read from the ``sharpit-report/1`` dict.

Every text goes through the report masker again, even though the sink masked it once: SARIF is uploaded to code
hosts, so a finding message is never trusted to be clean. A finding's file location, when it has one, becomes a
``%SRCROOT%``-relative POSIX URI; a path that is absolute, has a drive or scheme, or climbs out with ``..`` loses its
location and keeps the finding, and so does a path the masker changed. A finding without a file location carries
its target as a logical location.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from sharpit.engine.advisors.findings import assessed_in_part
from sharpit.engine.masking import Masker
from sharpit.engine.testsession.outcome import unchecked_advisors
from sharpit.engine.testsession.report import write_json

SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
# notification descriptor ids: sharpit names, pending a shape agreed with BootUI (jdubois/boot-ui#1794)
NOT_CHECKED = "SHARPIT-ADVISOR-NOT-CHECKED"
PARTIAL = "SHARPIT-ADVISOR-PARTIAL"
_NOT_RUN = frozenset({"UNKNOWN", "SKIPPED"})
_NO_PROOF = "having no finding from it is not proof there is none"
FINGERPRINT_KEY = (
    "sharpitFingerprint/v1"  # bump the suffix when the fingerprint algorithm changes, not when a rule's identities do
)
INFORMATION_URI = "https://github.com/ffroliva/sharpit"
SOURCE_ROOT = "%SRCROOT%"
_LEVELS = {"CRITICAL": "error", "HIGH": "error", "MEDIUM": "warning", "LOW": "note", "INFO": "note"}
_SCHEME_OR_DRIVE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def artifact_uri(path: str) -> str | None:
    """``path`` as a root-relative, percent-encoded POSIX URI, or None when it is empty or leaves the root."""
    posix = path.replace("\\", "/")
    if not posix or posix.startswith("/") or _SCHEME_OR_DRIVE.match(posix):
        return None
    parts = [part for part in posix.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return quote("/".join(parts), safe="/")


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


def _result(finding: Mapping[str, Any], masker: Masker) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ruleId": finding["ruleId"],
        "level": _LEVELS[finding["severity"]],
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


def _note(descriptor: str, text: str) -> dict[str, Any]:
    # text is fixed wording around ids and an already-masked reason: masking the whole again can swallow its tail
    return {"level": "note", "descriptor": {"id": descriptor}, "message": {"text": text}}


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


def _coverage(data: Mapping[str, Any], masker: Masker) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The run properties naming what the run did not check, and the notes for this run's own gaps (#328)."""
    not_checked, notes = _not_checked(data, masker)
    in_part = [advisor["advisor"] for advisor in data["advisors"] if _in_part(advisor)]
    notes.extend(
        _note(PARTIAL, f"advisor '{advisor}' assessed the application in part; {_NO_PROOF}") for advisor in in_part
    )
    properties = {
        "advisorsNotChecked": not_checked,
        "advisorsAssessedInPart": in_part,
        "warnings": [_text(masker, warning) for warning in data["warnings"]],
    }
    return properties, notes


def to_sarif(data: Mapping[str, Any], masker: Masker) -> dict[str, Any]:
    """One run: ``tool.driver`` names sharpit and each rule once; one result per finding, in report order.

    The run's properties and its one invocation carry what the run did not check; they add no result.
    """
    findings: list[Mapping[str, Any]] = data["findings"]
    rules = sorted({finding["ruleId"] for finding in findings})
    driver = {
        "name": "sharpit",
        "version": data["tool"]["version"],
        "informationUri": INFORMATION_URI,
        "rules": [{"id": rule} for rule in rules],
    }
    properties, notes = _coverage(data, masker)
    run = {
        "tool": {"driver": driver},
        # the run completed: its gaps are reported as notes, never as a failed execution
        "invocations": [{"executionSuccessful": True, "toolExecutionNotifications": notes}],
        "results": [_result(finding, masker) for finding in findings],
        "properties": properties,
    }
    return {"$schema": SCHEMA_URI, "version": "2.1.0", "runs": [run]}


def write_sarif(path: Path, data: Mapping[str, Any], masker: Masker) -> None:
    """UTF-8, atomic, like the JSON report (the xdist controller alone calls it, from ``write_report``)."""
    write_json(path, to_sarif(data, masker))
