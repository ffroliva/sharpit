"""The SARIF 2.1.0 writer (W9 task 3): schema-valid, masked, root-relative URIs, baseline as suppressions."""

from __future__ import annotations

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft4Validator

from engine.testsession.tsfakes import busy_part, render_parts
from sharpit.engine.testsession.outcome import ADVISORS_DISABLED, NO_APPLICATION
from sharpit.engine.testsession.sarif import FINGERPRINT_KEY, artifact_uri, to_sarif, write_sarif
from sharpit.engine.testsession.sink import report_masker
from test_masking_corpus import AWS_KEY, GITHUB_TOKEN

SCHEMA = Path(__file__).resolve().parents[2] / "fixtures" / "sarif" / "sarif-schema-2.1.0.json"


@cache
def _validator() -> Draft4Validator:
    return Draft4Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def _errors(document: dict[str, Any]) -> list[str]:
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in _validator().iter_errors(document)]


def _finding(**overrides: Any) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "ruleId": "sharpit.n-plus-one",
        "advisor": "test-runtime",
        "severity": "HIGH",
        "target": "GET /pets",
        "message": "5 identical SELECTs",
        "fingerprint": "test-runtime:sharpit.n-plus-one:0123456789abcdef",
        "testNodeId": "tests/test_pets.py::test_list",
        "dismissed": False,
        "observed": 5,
        "baselineState": None,
    }
    return finding | overrides


def _data(*findings: dict[str, Any]) -> dict[str, Any]:
    return {"tool": {"name": "sharpit", "version": "0.6.0"}, "findings": list(findings), "advisors": [], "warnings": []}


def _results(*findings: dict[str, Any]) -> list[dict[str, Any]]:
    return to_sarif(_data(*findings), report_masker())["runs"][0]["results"]


def test_vendored_schema_is_the_official_sarif_2_1_0_schema() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    Draft4Validator.check_schema(schema)
    assert schema["id"] == "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"


def test_rendered_report_converts_to_a_schema_valid_sarif_log() -> None:
    data = render_parts(busy_part())
    assert data["findings"], "the fixture must carry findings"

    document = to_sarif(data, report_masker())

    assert _errors(document) == []
    assert document["version"] == "2.1.0"
    assert len(document["runs"][0]["results"]) == len(data["findings"])


def test_every_shape_of_finding_is_schema_valid() -> None:
    findings = [
        _finding(),
        _finding(severity="INFO", baselineState="existing"),
        _finding(dismissed=True, testNodeId=None),
        _finding(location={"path": "src/app.py", "line": 12}),
        _finding(location={"path": "/etc/passwd"}),
    ]

    assert _errors(to_sarif(_data(*findings), report_masker())) == []


def test_driver_names_sharpit_and_lists_each_rule_once() -> None:
    document = to_sarif(_data(_finding(), _finding(ruleId="rest.unauthenticated")), report_masker())

    driver = document["runs"][0]["tool"]["driver"]
    assert driver["name"] == "sharpit"
    assert driver["version"] == "0.6.0"
    assert [rule["id"] for rule in driver["rules"]] == ["rest.unauthenticated", "sharpit.n-plus-one"]


@pytest.mark.parametrize(
    ("severity", "level"),
    [("CRITICAL", "error"), ("HIGH", "error"), ("MEDIUM", "warning"), ("LOW", "note"), ("INFO", "note")],
)
def test_level_follows_severity(severity: str, level: str) -> None:
    (result,) = _results(_finding(severity=severity))

    assert result["level"] == level


def test_result_carries_rule_id_and_the_versioned_location_free_fingerprint() -> None:
    (result,) = _results(_finding())

    assert result["ruleId"] == "sharpit.n-plus-one"
    assert result["partialFingerprints"] == {FINGERPRINT_KEY: "test-runtime:sharpit.n-plus-one:0123456789abcdef"}
    assert FINGERPRINT_KEY.endswith("/v1")


def test_baselined_finding_is_suppressed() -> None:
    (result,) = _results(_finding(baselineState="existing"))

    assert [s["kind"] for s in result.get("suppressions", [])] == ["external"]


def test_dismissed_finding_is_suppressed() -> None:
    (result,) = _results(_finding(dismissed=True))

    assert [s["kind"] for s in result.get("suppressions", [])] == ["external"]


@pytest.mark.parametrize("state", [None, "new"])
def test_new_or_unbaselined_finding_is_not_suppressed(state: str | None) -> None:
    (result,) = _results(_finding(baselineState=state))

    assert "suppressions" not in result


def test_accepted_finding_reason_is_recorded_in_sarif() -> None:
    finding = _finding(
        severity="INFO",
        reason="intentional fallback in test",
    )
    (result,) = _results(finding)

    assert result["properties"].get("reason") == "intentional fallback in test"
    assert [s["kind"] for s in result.get("suppressions", [])] == ["inSource"]
    assert [s["justification"] for s in result.get("suppressions", [])] == ["intentional fallback in test"]


def test_location_less_finding_keeps_its_target_as_a_logical_location() -> None:
    (result,) = _results(_finding())

    (location,) = result["locations"]
    assert "physicalLocation" not in location
    assert location.get("logicalLocations") == [{"fullyQualifiedName": "GET /pets"}]


def test_location_is_root_relative() -> None:
    (result,) = _results(_finding(location={"path": "src/app/main.py", "line": 7}))

    physical = result["locations"][0].get("physicalLocation", {})
    assert physical.get("artifactLocation") == {"uri": "src/app/main.py", "uriBaseId": "%SRCROOT%"}
    assert physical.get("region") == {"startLine": 7}


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        ("src/app.py", "src/app.py"),
        ("src\\app\\main.py", "src/app/main.py"),  # Windows separators become POSIX
        ("./src/app.py", "src/app.py"),
        ("src/my file#1.py", "src/my%20file%231.py"),
        ("src/caf\u00e9.py", "src/caf%C3%A9.py"),
    ],
)
def test_artifact_uri_is_posix_and_percent_encoded(path: str, uri: str) -> None:
    assert artifact_uri(path) == uri


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../secrets.py",
        "src/../../escape.py",
        "src\\..\\..\\escape.py",
        "C:\\Users\\dev\\app.py",
        "C:app.py",
        "c:/app.py",
        "\\\\server\\share\\app.py",
        "file:///etc/passwd",
        "https://example.com/app.py",
    ],
)
def test_artifact_uri_rejects_paths_outside_the_root(path: str) -> None:
    assert artifact_uri(path) is None


def test_escaping_location_is_dropped_but_the_finding_kept() -> None:
    (result,) = _results(_finding(location={"path": "../outside.py", "line": 3}))

    (location,) = result["locations"]
    assert "physicalLocation" not in location
    assert result["ruleId"] == "sharpit.n-plus-one"


def test_masked_path_drops_the_physical_location() -> None:
    # a masked path names no real file: the finding keeps only its logical location
    (result,) = _results(_finding(location={"path": f"src/{AWS_KEY}.py", "line": 1}))

    (location,) = result["locations"]
    assert "physicalLocation" not in location
    assert location.get("logicalLocations") == [{"fullyQualifiedName": "GET /pets"}]


def test_planted_secrets_never_reach_the_sarif_file(tmp_path: Path) -> None:
    planted = _finding(
        message=f"token {GITHUB_TOKEN} leaked",
        target=f"GET /keys?k={AWS_KEY}",
        testNodeId=f"tests/test_a.py::test_x[{GITHUB_TOKEN}]",
        location={"path": f"src/{AWS_KEY}.py", "line": 1},
    )
    target = tmp_path / "out" / "sharpit.sarif"

    write_sarif(target, _data(planted), report_masker())

    text = target.read_text(encoding="utf-8")
    assert GITHUB_TOKEN not in text
    assert AWS_KEY not in text
    assert "leaked" in text


def test_write_sarif_writes_valid_json(tmp_path: Path) -> None:
    target = tmp_path / "sharpit.sarif"

    write_sarif(target, _data(_finding()), report_masker())

    assert _errors(json.loads(target.read_text(encoding="utf-8"))) == []


# --- #328: the run carries what it did not check ------------------------------------------------------------------

NOT_CHECKED = "SHARPIT-ADVISOR-NOT-CHECKED"
PARTIAL = "SHARPIT-ADVISOR-PARTIAL"
STANDING_WARNING = "sqlalchemy: driver calls made outside SQLAlchemy are not traced"
NEVER_RUN_UNDER_PYTEST = ["vulnerabilities", "http-security", "pentesting"]


def _app(status: str, reason: str | None = None, **evidence: Any) -> dict[str, Any]:
    return {"app": "appmod:app", "status": status, "reason": reason, "evidence": evidence}


def _advisor(advisor: str, status: str, reason: str | None = None, *apps: dict[str, Any]) -> dict[str, Any]:
    return {"advisor": advisor, "status": status, "reason": reason, "apps": list(apps), "findings": []}


def _report(*advisors: dict[str, Any], warnings: tuple[str, ...] = ()) -> dict[str, Any]:
    return _data() | {"advisors": list(advisors), "warnings": list(warnings)}


def _run(data: dict[str, Any]) -> dict[str, Any]:
    return to_sarif(data, report_masker())["runs"][0]


def _properties(data: dict[str, Any]) -> dict[str, Any]:
    return _run(data).get("properties", {})


def _notifications(data: dict[str, Any]) -> list[dict[str, Any]]:
    invocations = _run(data).get("invocations", [])
    return [note for invocation in invocations for note in invocation.get("toolExecutionNotifications", [])]


def _not_checked(data: dict[str, Any]) -> list[str]:
    return [entry["advisor"] for entry in _properties(data).get("advisorsNotChecked", [])]


def _passed(advisor: str) -> dict[str, Any]:
    return _advisor(advisor, "PASSED", None, _app("PASSED", coverageComplete=True))


ASSESSING = ["rest-api", "database-advisor", "security", "architecture", "fastapi"]


def test_a_fully_assessed_run_with_a_standing_warning_has_one_invocation_and_no_notification() -> None:
    data = _report(*map(_passed, ASSESSING), warnings=(STANDING_WARNING,))

    assert _run(data).get("invocations") == [{"executionSuccessful": True, "toolExecutionNotifications": []}]


def test_a_fully_assessed_run_lists_only_the_advisors_pytest_never_runs_as_not_checked() -> None:
    data = _report(*map(_passed, ASSESSING))

    assert _not_checked(data) == NEVER_RUN_UNDER_PYTEST


def test_an_app_reading_advisor_with_no_app_is_not_checked_with_its_reason_and_one_note() -> None:
    data = _report(_advisor("rest-api", "UNKNOWN", NO_APPLICATION))

    entries = _properties(data).get("advisorsNotChecked", [])
    assert {"advisor": "rest-api", "status": "UNKNOWN", "reason": NO_APPLICATION} in entries
    notes = _notifications(data)
    assert [note["descriptor"]["id"] for note in notes] == [NOT_CHECKED]
    assert NO_APPLICATION in notes[0]["message"]["text"]


def test_advisors_disabled_carries_its_reason() -> None:
    data = _report(_advisor("rest-api", "UNKNOWN", ADVISORS_DISABLED))

    reasons = [e["reason"] for e in _properties(data).get("advisorsNotChecked", []) if e["advisor"] == "rest-api"]
    assert reasons == [ADVISORS_DISABLED]


def test_advisors_with_no_report_entry_are_not_checked_with_null_status_and_no_note() -> None:
    data = _report(*map(_passed, ASSESSING))

    entries = _properties(data).get("advisorsNotChecked", [])
    assert entries == [{"advisor": advisor, "status": None, "reason": None} for advisor in NEVER_RUN_UNDER_PYTEST]
    assert _notifications(data) == []


def test_an_opted_in_http_security_that_was_not_assessed_gets_a_note() -> None:
    data = _report(*map(_passed, ASSESSING), _advisor("http-security", "SKIPPED", "no request was recorded"))

    notes = _notifications(data)
    assert [note["descriptor"]["id"] for note in notes] == [NOT_CHECKED]
    assert "'http-security'" in notes[0]["message"]["text"]


def test_an_advisor_with_one_assessed_app_is_checked_and_gets_no_not_checked_note() -> None:
    """The note follows the not-checked list: an advisor that assessed one app is checked, whatever its worst status."""
    data = _report(_advisor("rest-api", "UNKNOWN", "app b failed to load", _app("PASSED"), _app("UNKNOWN", "boom")))

    assert "rest-api" not in _not_checked(data)
    assert NOT_CHECKED not in [note["descriptor"]["id"] for note in _notifications(data)]


@pytest.mark.parametrize(
    "app",
    [_app("PARTIAL", "routes behind a lazy router"), _app("FAILED", None, coverageComplete=False)],
    ids=["partial", "failed-with-coverage-gap"],
)
def test_an_advisor_assessed_in_part_is_listed_with_one_partial_note(app: dict[str, Any]) -> None:
    data = _report(_advisor("rest-api", app["status"], app["reason"], app))

    assert _properties(data).get("advisorsAssessedInPart") == ["rest-api"]
    notes = _notifications(data)
    assert [note["descriptor"]["id"] for note in notes] == [PARTIAL]
    assert "rest-api" not in _not_checked(data)


def test_a_failed_advisor_with_complete_coverage_is_not_assessed_in_part() -> None:
    data = _report(_advisor("rest-api", "FAILED", None, _app("FAILED", None, coverageComplete=True)))

    assert _properties(data).get("advisorsAssessedInPart") == []
    assert _notifications(data) == []


def test_each_warning_is_carried_once_in_report_order_and_creates_no_note() -> None:
    warnings = ("first limitation", STANDING_WARNING, "NO_SQL_EXECUTED: the run executed no SQL")
    data = _report(*map(_passed, ASSESSING), warnings=warnings)

    assert _properties(data).get("warnings") == list(warnings)
    assert _notifications(data) == []


def test_every_notification_is_a_note_in_registry_then_report_order() -> None:
    data = _report(
        _advisor("security", "PARTIAL", "part", _app("PARTIAL", "part")),
        _advisor("fastapi", "SKIPPED", "skipped"),
        _advisor("rest-api", "UNKNOWN", NO_APPLICATION),
        _advisor("architecture", "PARTIAL", "part", _app("PARTIAL", "part")),
    )

    notes = _notifications(data)
    assert {note["level"] for note in notes} == {"note"}
    assert [(note["descriptor"]["id"], note["message"]["text"].split("'")[1]) for note in notes] == [
        (NOT_CHECKED, "rest-api"),
        (NOT_CHECKED, "fastapi"),
        (PARTIAL, "security"),
        (PARTIAL, "architecture"),
    ]


def test_secret_shaped_reasons_and_warnings_are_masked_in_the_sarif_file(tmp_path: Path) -> None:
    data = _report(
        _advisor("rest-api", "UNKNOWN", f"module unreadable: token={GITHUB_TOKEN}"),
        warnings=(f"source limitation near aws_key={AWS_KEY}",),
    )
    target = tmp_path / "sharpit.sarif"

    write_sarif(target, data, report_masker())

    text = target.read_text(encoding="utf-8")
    assert GITHUB_TOKEN not in text
    assert AWS_KEY not in text
    assert text.count("module unreadable") == 2  # the property and the note both carry the masked reason
    assert "source limitation near" in text


def test_a_reason_ending_in_a_masked_value_keeps_the_rest_of_the_note() -> None:
    data = _report(_advisor("rest-api", "UNKNOWN", "password=Example1Value22 token x"))

    document = to_sarif(data, report_masker())

    [note] = document["runs"][0]["invocations"][0]["toolExecutionNotifications"]
    assert note["message"]["text"].endswith("having no finding from it is not proof there is none")


def test_a_run_with_gaps_is_schema_valid_with_its_invocation() -> None:
    data = render_parts(busy_part()) | {
        "advisors": [
            _advisor("rest-api", "UNKNOWN", NO_APPLICATION),
            _advisor("security", "PARTIAL", "part", _app("PARTIAL", "part")),
        ],
        "warnings": [STANDING_WARNING],
    }

    document = to_sarif(data, report_masker())

    assert "invocations" in document["runs"][0]
    assert _errors(document) == []


def test_the_coverage_properties_change_no_result_and_leave_the_report_untouched() -> None:
    """A characterization pin: the gap data adds run properties and notes only."""
    plain = render_parts(busy_part())
    gaps = copy.deepcopy(plain) | {
        "advisors": [_advisor("rest-api", "UNKNOWN", NO_APPLICATION)],
        "warnings": [STANDING_WARNING],
    }
    before = copy.deepcopy(gaps)

    results = _run(gaps)["results"]

    assert results == _run(plain)["results"]
    assert gaps == before
