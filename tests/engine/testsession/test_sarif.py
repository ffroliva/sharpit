"""The SARIF 2.1.0 writer (W9 task 3): schema-valid, masked, root-relative URIs, baseline as suppressions."""

from __future__ import annotations

import contextlib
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
        ("src/100%25.py", "src/100%2525.py"),  # a percent sign in a file name is never read as an escape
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
        "./C:/app.py",
        "\\\\server\\share\\app.py",
        "file:///etc/passwd",
        "https://example.com/app.py",
    ],
)
def test_artifact_uri_rejects_paths_outside_the_root(path: str) -> None:
    assert artifact_uri(path) is None


def test_a_file_name_that_is_not_text_has_no_uri() -> None:
    uri: str | None = "raised"

    with contextlib.suppress(UnicodeEncodeError):
        uri = artifact_uri("src/\udcff.py")

    assert uri is None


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


# --- the rules of the driver ---------------------------------------------------------------------------------------


def _rules(*findings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    driver = to_sarif(_data(*findings), report_masker())["runs"][0]["tool"]["driver"]
    return {rule["id"]: rule for rule in driver["rules"]}


def _security(rule_id: str, severity: str) -> dict[str, Any]:
    return _finding(ruleId=rule_id, advisor="security", severity=severity)


# ported: CiSarifTests.indexesEachRuleOnceAndTagsOnlySecurityRulesWithASecuritySeverity
def test_a_rule_carries_its_name_short_text_level_and_advisor_tag() -> None:
    rule = _rules(_finding(ruleId="ARCH-CODE-001", advisor="architecture", severity="MEDIUM"))["ARCH-CODE-001"]

    assert rule.get("name") == "ARCH-CODE-001"
    assert rule.get("shortDescription") == {"text": "sharpit architecture rule ARCH-CODE-001"}
    assert rule.get("defaultConfiguration") == {"level": "warning"}
    assert rule.get("properties") == {"tags": ["architecture"]}


# ported: CiSarifTests.indexesEachRuleOnceAndTagsOnlySecurityRulesWithASecuritySeverity
@pytest.mark.parametrize(
    ("severity", "number"), [("CRITICAL", "9.5"), ("HIGH", "8.0"), ("MEDIUM", "5.5"), ("LOW", "2.0")]
)
def test_a_security_rule_carries_the_security_severity_of_its_severity(severity: str, number: str) -> None:
    rule = _rules(_security("SEC-CORS-001", severity))["SEC-CORS-001"]

    assert rule.get("properties") == {"tags": ["security"], "security-severity": number}


# ported: CiSarifTests.indexesEachRuleOnceAndTagsOnlySecurityRulesWithASecuritySeverity
def test_an_informational_security_rule_has_no_security_severity() -> None:
    rule = _rules(_security("SEC-CORS-001", "INFO"))["SEC-CORS-001"]

    assert rule.get("properties") == {"tags": ["security"]}


@pytest.mark.parametrize("severities", [("INFO", "HIGH"), ("HIGH", "INFO")])
def test_a_rule_takes_its_level_from_its_most_severe_finding(severities: tuple[str, str]) -> None:
    rule = _rules(*(_security("SEC-CORS-001", severity) for severity in severities))["SEC-CORS-001"]

    assert rule.get("defaultConfiguration") == {"level": "error"}
    assert rule.get("properties", {}).get("security-severity") == "8.0"


# ported: CiSarifTests.indexesEachRuleOnceAndTagsOnlySecurityRulesWithASecuritySeverity
def test_each_result_points_at_its_rule_by_index() -> None:
    run = to_sarif(_data(_finding(ruleId="b"), _finding(ruleId="a"), _finding(ruleId="b")), report_masker())["runs"][0]

    assert [result.get("ruleIndex") for result in run["results"]] == [1, 0, 1]
    assert [rule["id"] for rule in run["tool"]["driver"]["rules"]] == ["a", "b"]


# ported: CiSarifTests.gateRulesCarryTheirCweAndOwaspClassification
def test_a_runtime_observation_rule_carries_its_cwe_and_owasp_classification() -> None:
    rule = _rules(_finding(ruleId="request-input-in-sink"))["request-input-in-sink"]

    properties = rule.get("properties", {})
    assert properties.get("tags") == [
        "security-sinks",
        "security",
        "external/cwe/cwe-74",
        "external/owasp/owasp-a03",
    ]
    assert properties.get("cwe") == ["CWE-74"]
    assert properties.get("owasp") == ["A03:2021-Injection"]
    assert properties.get("evidence") == "runtime-observation"
    assert "security-severity" not in properties
    assert "not proof of an exploitable vulnerability" in rule.get("fullDescription", {}).get("text", "")


def test_a_log_with_every_kind_of_rule_is_schema_valid() -> None:
    findings = (_finding(), _security("SEC-CORS-001", "HIGH"), _finding(ruleId="request-input-in-sink"))

    assert _errors(to_sarif(_data(*findings), report_masker())) == []


# --- what the run did not exercise ---------------------------------------------------------------------------------

RUNTIME_COVERAGE = "SHARPIT-RUNTIME-COVERAGE"
COVERAGE_KEYS = ("routesNotExercised", "checksNotRun", "eventsDropped", "requestsNotSampled")


def _measured(**counts: Any) -> dict[str, Any]:
    return _report(*map(_passed, ASSESSING)) | {"runtimeCoverage": dict.fromkeys(COVERAGE_KEYS, 0) | counts}


def _counts(data: dict[str, Any]) -> list[Any]:
    properties = _properties(data)
    return [properties.get(key, "absent") for key in COVERAGE_KEYS]


def test_a_run_that_measured_no_runtime_coverage_says_null_and_never_zero() -> None:
    data = _report(*map(_passed, ASSESSING))

    assert _counts(data) == [None, None, None, None]
    assert _notifications(data) == []


# ported: CiSarifTests.carriesUnexercisedRoutesChecksNotRunAndDroppedEventsIntoRunPropertiesAndNoteNotification
def test_coverage_gaps_are_run_properties_and_one_note() -> None:
    data = _measured(routesNotExercised=7, checksNotRun=3, eventsDropped=2, requestsNotSampled=5)

    assert _counts(data) == [7, 3, 2, 5]
    assert _run(data)["results"] == []
    notes = _notifications(data)
    assert [(note["level"], note["descriptor"]["id"]) for note in notes] == [("note", RUNTIME_COVERAGE)]
    assert notes[0]["message"]["text"] == (
        "Runtime coverage recorded routesNotExercised=7, checksNotRun=3, eventsDropped=2, requestsNotSampled=5; "
        "having no finding from unexercised routes or skipped checks is not proof there is none."
    )


# ported: CiSarifTests.carriesUnexercisedRoutesChecksNotRunAndDroppedEventsIntoRunPropertiesAndNoteNotification
def test_complete_runtime_coverage_is_zero_without_a_note() -> None:
    data = _measured()

    assert _counts(data) == [0, 0, 0, 0]
    assert _notifications(data) == []


@pytest.mark.parametrize("key", COVERAGE_KEYS)
def test_one_coverage_gap_is_enough_for_the_note(key: str) -> None:
    notes = _notifications(_measured(**{key: 1}))

    assert [note["descriptor"]["id"] for note in notes] == [RUNTIME_COVERAGE]


@pytest.mark.parametrize("value", [None, -1, True, 1.5, "7", [1]])
def test_a_count_that_is_no_count_is_unknown_never_zero(value: Any) -> None:
    data = _measured(eventsDropped=value)

    assert _counts(data) == [0, 0, None, 0]
    assert ["eventsDropped=unknown" in note["message"]["text"] for note in _notifications(data)] == [True]


def test_a_coverage_note_is_schema_valid() -> None:
    assert _errors(to_sarif(_measured(eventsDropped=2, checksNotRun=None), report_masker())) == []


# --- the output file -----------------------------------------------------------------------------------------------


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("this machine cannot create symbolic links")


def test_a_symbolic_link_as_output_is_refused_and_its_target_kept(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("kept", encoding="utf-8")
    link = tmp_path / "sharpit.sarif"
    _link(link, victim)
    refusal = None

    try:
        write_sarif(link, _data(_finding()), report_masker())
    except OSError as exc:
        refusal = str(exc)

    assert "symbolic link" in (refusal or "")
    assert link.is_symlink()
    assert victim.read_text(encoding="utf-8") == "kept"


def test_a_symbolic_link_as_output_directory_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _link(tmp_path / "out", outside)
    refusal = None

    try:
        write_sarif(tmp_path / "out" / "sharpit.sarif", _data(_finding()), report_masker())
    except OSError as exc:
        refusal = str(exc)

    assert "symbolic link" in (refusal or "")
    assert list(outside.iterdir()) == []


def test_a_link_planted_at_a_predictable_temporary_name_is_not_written_through(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("kept", encoding="utf-8")
    _link(tmp_path / "sharpit.sarif.tmp", victim)

    write_sarif(tmp_path / "sharpit.sarif", _data(_finding()), report_masker())

    assert victim.read_text(encoding="utf-8") == "kept"


def test_a_failed_write_keeps_the_previous_file_and_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sharpit.sarif"
    target.write_text("previous", encoding="utf-8")

    def _refuse(*_args: object) -> None:
        raise OSError("the rename failed")

    monkeypatch.setattr("os.replace", _refuse)
    with pytest.raises(OSError, match="the rename failed"):
        write_sarif(target, _data(_finding()), report_masker())

    assert [path.name for path in tmp_path.iterdir()] == ["sharpit.sarif"]
    assert target.read_text(encoding="utf-8") == "previous"


# --- the baseline summary ------------------------------------------------------------------------------------------

INCONCLUSIVE = "SHARPIT-BASELINE-INCONCLUSIVE"


def _baselined(**counts: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {"path": "b.json", "sha256": "ab" * 32, "existing": 4, "new": 1, "fixed": 2}
    return _report(*map(_passed, ASSESSING)) | {"baseline": summary | {"inconclusive": 0} | counts}


# ported: CiBaselineTests.bundleEvaluatorAndSarifEnforceExactBaselineDigestAndReportInconclusiveNotes
def test_the_baseline_summary_is_a_run_property() -> None:
    assert _properties(_baselined(inconclusive=3)).get("baseline") == {
        "baselineSha256": "ab" * 32,
        "new": 1,
        "present": 4,
        "fixed": 2,
        "inconclusive": 3,
    }


# ported: CiBaselineTests.bundleEvaluatorAndSarifEnforceExactBaselineDigestAndReportInconclusiveNotes
def test_inconclusive_baseline_entries_raise_one_note() -> None:
    notes = _notifications(_baselined(inconclusive=3))

    assert [(note["level"], note["descriptor"]["id"]) for note in notes] == [("note", INCONCLUSIVE)]
    assert notes[0]["message"]["text"] == (
        "Baseline comparison marked 3 absent finding(s) as inconclusive because the run did not prove them fixed; "
        "they were not marked fixed."
    )


def test_a_baseline_without_inconclusive_entries_raises_no_note() -> None:
    assert _notifications(_baselined()) == []


def test_a_partial_run_leaves_the_fixed_and_inconclusive_counts_unknown() -> None:
    data = _baselined(fixed=None, inconclusive=None)

    summary = _properties(data).get("baseline", {})
    assert summary.get("fixed", "absent") is None
    assert summary.get("inconclusive", "absent") is None
    assert _notifications(data) == []


def test_a_run_without_a_baseline_has_no_baseline_summary() -> None:
    assert "baseline" not in _properties(_report(*map(_passed, ASSESSING)) | {"baseline": None})


def test_a_log_with_a_baseline_summary_is_schema_valid() -> None:
    assert _errors(to_sarif(_baselined(inconclusive=2, fixed=None), report_masker())) == []


def test_an_inactive_secret_output_gate_is_listed_in_gates_not_checked_without_a_note() -> None:
    off = _report(*map(_passed, ASSESSING)) | {"gates": {"secretOutput": False}}
    on = _report(*map(_passed, ASSESSING)) | {"gates": {"secretOutput": True}}

    assert _properties(off).get("gatesNotChecked") == [
        {"gate": "sharpit.secret-output", "status": None, "reason": None}
    ]
    assert _notifications(off) == []
    assert _properties(on).get("gatesNotChecked") == []
    assert _errors(to_sarif(off, report_masker())) == []
