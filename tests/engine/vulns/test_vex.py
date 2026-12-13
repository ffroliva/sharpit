import json

import pytest

from sharpit.engine.collectors.vulns import vex
from sharpit.engine.collectors.vulns.vex import CycloneDxVexFile, VexError, VulnerabilityTriage
from sharpit.settings import load_settings


# ported: VexJsonTests.rewritesADocumentWithoutChangingItsValues
def test_set_writes_cyclonedx_vex_and_round_trips_pypi_name(tmp_path):
    path = tmp_path / "nested" / "triage.json"
    store = CycloneDxVexFile(path)
    key = "GHSA-example::pypi:my_pkg.name"

    store.set(key, VulnerabilityTriage("NOT_AFFECTED", "code_not_reachable"))

    decision = store.decisions()[key]
    assert decision.state == "NOT_AFFECTED"
    assert decision.justification == "code_not_reachable"
    contents = path.read_text(encoding="utf-8")
    assert '"specVersion": "1.6"' in contents
    assert '"purl": "pkg:pypi/my_pkg.name"' in contents
    assert '"state": "not_affected"' in contents
    assert store.clear(key) is True
    assert store.decisions() == {}


def test_nonblank_vex_justification_is_not_trimmed_before_validation():
    error = None

    try:
        VulnerabilityTriage("NOT_AFFECTED", " code_not_reachable ")
    except VexError as exc:
        error = exc

    assert error is not None
    assert error.status == 400


# ported: VulnerabilityTriageTests.unreadableVexIoDoesNotBreakReportsOrBlockClearingLegacyDismissals
@pytest.mark.parametrize(
    "contents",
    [
        "{not json",
        '{"bomFormat":"CycloneDX","bomFormat":"SPDX","vulnerabilities":[]}',
        '{"bomFormat":"CycloneDX","vulnerabilities":[NaN]}',
        '{"bomFormat":"CycloneDX","vulnerabilities":[' + "[" * 65 + "0" + "]" * 65 + "]}",
    ],
)
def test_invalid_vex_is_unreadable_and_never_overwritten(tmp_path, contents):
    path = tmp_path / "vex.json"
    path.write_text(contents, encoding="utf-8")
    store = CycloneDxVexFile(path)

    assert store.decisions() == {}
    with pytest.raises(VexError, match="unreadable"):
        store.set("GHSA-example::pypi:demo", VulnerabilityTriage("CONFIRMED"))
    assert path.read_text(encoding="utf-8") == contents


# ported: VulnerabilityTriageTests.statementsBootUiCannotMapAreNeitherAppliedNorOverwritten
@pytest.mark.parametrize(
    "analysis",
    ['{"state":"not_affected","justification":7}', '{"state":"exploitable","response":[7]}'],
)
def test_malformed_analysis_is_ignored_without_crashing_reads(tmp_path, analysis):
    path = tmp_path / "vex.json"
    path.write_text(
        '{"bomFormat":"CycloneDX","vulnerabilities":[{"id":"GHSA-example","analysis":'
        + analysis
        + ',"affects":[{"ref":"pkg:pypi/demo"}]}]}',
        encoding="utf-8",
    )

    assert CycloneDxVexFile(path).decisions() == {}


# ported: VulnerabilityTriageTests.statementsBootUiCannotMapAreNeitherAppliedNorOverwritten
@pytest.mark.parametrize(
    "ref,extra",
    [
        ("pkg:pypi/requests", ',"versions":["2.0.0"]'),
        ("pkg:pypi/requests@2.0.0", ""),
        ("pkg:pypi/requests?qualifier=x", ""),
        ("pkg:pypi/requests#subpath=x", ""),
    ],
)
def test_conflicting_vex_statement_is_neither_applied_nor_edited(tmp_path, ref, extra):
    path = tmp_path / "vex.json"
    initial = (
        '{"bomFormat":"CycloneDX","vulnerabilities":[{"id":"GHSA-1",'
        '"analysis":{"state":"not_affected","justification":"code_not_reachable"},'
        f'"affects":[{{"ref":"{ref}"{extra}}}]}}]}}'
    )
    path.write_text(initial, encoding="utf-8")
    store = CycloneDxVexFile(path)
    key = "GHSA-1::pypi:requests"

    assert store.decisions() == {}
    with pytest.raises(VexError, match="cannot be edited"):
        store.set(key, VulnerabilityTriage("CONFIRMED"))
    assert path.read_text(encoding="utf-8") == initial
    with pytest.raises(VexError, match="cannot be edited"):
        store.clear(key)
    assert path.read_text(encoding="utf-8") == initial


def test_noncanonical_purl_is_not_managed_or_edited(tmp_path):
    path = tmp_path / "vex.json"
    initial = (
        '{"bomFormat":"CycloneDX","vulnerabilities":[{"id":"GHSA-1",'
        '"analysis":{"state":"not_affected","justification":"code_not_reachable"},'
        '"affects":[{"ref":"pkg:pypi/%72equests"}]}]}'
    )
    path.write_text(initial, encoding="utf-8")
    store = CycloneDxVexFile(path)
    key = "GHSA-1::pypi:requests"

    assert store.decisions() == {}
    with pytest.raises(VexError, match="cannot be edited"):
        store.set(key, VulnerabilityTriage("CONFIRMED"))
    with pytest.raises(VexError, match="cannot be edited"):
        store.clear(key)
    assert path.read_text(encoding="utf-8") == initial


# ported: VulnerabilityTriageTests.triageReplacesLegacyDismissalsAndClearingNeverCreatesTheFile
def test_decisions_for_missing_file_create_neither_file_nor_parent(tmp_path):
    path = tmp_path / "missing" / "vex.json"

    assert CycloneDxVexFile(path).decisions() == {}
    assert not path.parent.exists()


# new: sharpit caps the VEX file read before parsing it
def test_oversized_vex_is_never_rewritten(tmp_path):
    path = tmp_path / "vex.json"
    contents = b" " * (4 * 1024 * 1024 + 1)
    path.write_bytes(contents)

    assert CycloneDxVexFile(path).decisions() == {}
    store, triage = CycloneDxVexFile(path), VulnerabilityTriage("CONFIRMED")
    with pytest.raises(VexError, match="unreadable"):
        store.set("GHSA-example::pypi:demo", triage)
    assert path.read_bytes() == contents


def test_unmanaged_statement_count_does_not_make_vex_unreadable_or_block_write(tmp_path):
    path = tmp_path / "vex.json"
    statements = [{"id": f"OTHER-{index}", "affects": [{"ref": "pkg:maven/a/b"}]} for index in range(1001)]
    path.write_text(json.dumps({"bomFormat": "CycloneDX", "vulnerabilities": statements}), encoding="utf-8")
    store = CycloneDxVexFile(path)
    error = None

    try:
        store.set("GHSA-example::pypi:demo", VulnerabilityTriage("CONFIRMED"))
    except VexError as exc:
        error = exc

    assert error is None
    assert len(json.loads(path.read_text(encoding="utf-8"))["vulnerabilities"]) == 1002


def test_vex_errors_do_not_expose_path_or_os_error(tmp_path):
    path = tmp_path / "secret-directory" / "missing.json"
    store = CycloneDxVexFile(path)
    store.set("GHSA-example::pypi:demo", VulnerabilityTriage("CONFIRMED"))
    path.write_text("invalid", encoding="utf-8")

    with pytest.raises(VexError) as error:
        store.set("GHSA-example::pypi:demo", VulnerabilityTriage("FALSE_POSITIVE"))

    assert str(path) not in str(error.value)
    assert "[Errno" not in str(error.value)
    assert path.read_text(encoding="utf-8") == "invalid"


def test_vex_write_preserves_unmanaged_fields_and_number_lexemes(tmp_path):
    path = tmp_path / "vex.json"
    initial = '{"bomFormat":"CycloneDX","version":7,"metadata":{"score":1.50e3},"vulnerabilities":[]}'
    path.write_text(initial, encoding="utf-8")

    CycloneDxVexFile(path).set("GHSA-example::pypi:demo", VulnerabilityTriage("CONFIRMED"))

    written = path.read_text(encoding="utf-8")
    assert '"version": 8' in written
    assert '"score": 1.50e3' in written
    assert '"metadata"' in written


def test_accepting_risk_preserves_other_analysis_responses(tmp_path):
    path = tmp_path / "vex.json"
    path.write_text(
        '{"bomFormat":"CycloneDX","vulnerabilities":[{"id":"GHSA-example",'
        '"analysis":{"state":"exploitable","response":["update"]},'
        '"affects":[{"ref":"pkg:pypi/demo"}]}]}',
        encoding="utf-8",
    )

    CycloneDxVexFile(path).set("GHSA-example::pypi:demo", VulnerabilityTriage("ACCEPTED_RISK"))

    written = path.read_text(encoding="utf-8")
    assert '"update"' in written
    assert '"will_not_fix"' in written


def test_vex_path_setting_is_absolute_at_load_time(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    settings = load_settings({}, {"SHARPIT_VULNERABILITIES_VEX_FILE": "state/vex.json"})

    assert settings.vulnerabilities_vex_file == str((tmp_path / "state" / "vex.json").absolute())


# ported: VulnerabilityTriageTests.statesProjectToVexAndOnlyConfirmedRemainsCounted
def test_confirmed_is_the_only_non_suppressing_triage_state():
    assert VulnerabilityTriage("ACCEPTED_RISK").suppresses is True
    assert VulnerabilityTriage("CONFIRMED").suppresses is False


@pytest.mark.parametrize("control", ["\u0080", "\u009f"])
def test_validate_key_rejects_all_iso_control_characters(control: str):
    error = None

    try:
        CycloneDxVexFile("unused.json").set(f"CVE-1{control}::pypi:x", VulnerabilityTriage("CONFIRMED"))
    except VexError as exc:
        error = exc

    assert error is not None
    assert error.status == 400


def test_component_map_is_built_once_per_document_not_per_statement(tmp_path, monkeypatch):
    path = tmp_path / "vex.json"
    components = [{"bom-ref": f"c{index}", "purl": f"pkg:pypi/p{index}"} for index in range(50)]
    statements = [{"id": f"OTHER-{index}", "affects": [{"ref": f"c{index}"}]} for index in range(50)]
    document = {"bomFormat": "CycloneDX", "components": components, "vulnerabilities": statements}
    path.write_text(json.dumps(document), encoding="utf-8")
    built = []
    real = vex._component_purls
    monkeypatch.setattr(vex, "_component_purls", lambda root: built.append(1) or real(root))
    store = CycloneDxVexFile(path)

    store.decisions()
    reading = len(built)
    store.set("GHSA-example::pypi:demo", VulnerabilityTriage("CONFIRMED"))
    writing = len(built) - reading

    assert reading <= 2
    assert writing <= 4


def _document(tmp_path, statement_ref, **parts):
    path = tmp_path / "vex.json"
    statement = {"id": "GHSA-example", "analysis": {"state": "exploitable"}, "affects": [{"ref": statement_ref}]}
    path.write_text(json.dumps({"bomFormat": "CycloneDX", "vulnerabilities": [statement], **parts}), encoding="utf-8")
    return path


# As CycloneDxVexFile.componentPurls in BootUI: a duplicated bom-ref names no package.
def test_duplicated_component_ref_names_no_package(tmp_path):
    components = [{"bom-ref": "x", "purl": "pkg:pypi/widget"}, {"bom-ref": "x", "purl": "pkg:pypi/other"}]

    store = CycloneDxVexFile(_document(tmp_path, "x", components=components))

    assert store.decisions() == {}


# new: a hand-edited file can hold an unpaired surrogate, which cannot be percent-encoded
def test_surrogate_in_a_file_purl_names_no_package(tmp_path):
    store = CycloneDxVexFile(_document(tmp_path, "pkg:pypi/\ud800"))

    assert store.decisions() == {}
    store.set("GHSA-example::pypi:widget", VulnerabilityTriage("CONFIRMED"))
    assert list(store.decisions()) == ["GHSA-example::pypi:widget"]


# ported: VulnerabilityTriageTests.resolvesCycloneDxComponentBomRefs
@pytest.mark.parametrize(
    "parts",
    [
        {"components": [{"bom-ref": "app", "components": [{"bom-ref": "x", "purl": "pkg:pypi/widget"}]}]},
        {"services": [{"bom-ref": "x", "purl": "pkg:pypi/widget"}]},
        {"metadata": {"component": {"bom-ref": "x", "purl": "pkg:pypi/widget"}}},
        {"metadata": {"tools": {"components": [{"bom-ref": "x", "purl": "pkg:pypi/widget"}]}}},
    ],
)
def test_component_ref_is_resolved_wherever_cyclonedx_puts_the_component(tmp_path, parts):
    store = CycloneDxVexFile(_document(tmp_path, "x", **parts))

    assert list(store.decisions()) == ["GHSA-example::pypi:widget"]


# As CycloneDxVexFile.packageName in BootUI: the reference itself is read before the component map.
def test_direct_purl_reference_is_not_redirected_by_a_component_ref(tmp_path):
    components = [{"bom-ref": "pkg:pypi/widget", "purl": "pkg:pypi/other"}]

    store = CycloneDxVexFile(_document(tmp_path, "pkg:pypi/widget", components=components))

    assert list(store.decisions()) == ["GHSA-example::pypi:widget"]


def test_triage_key_with_a_colon_in_the_package_name_is_rejected(tmp_path):
    store = CycloneDxVexFile(tmp_path / "vex.json")

    with pytest.raises(VexError):
        store.set("V-1::pypi:widget:private", VulnerabilityTriage("CONFIRMED"))


def _statements(tmp_path, **statement):
    path = tmp_path / "vex.json"
    node = {"id": "GHSA-example", "affects": [{"ref": "pkg:pypi/widget"}], **statement}
    path.write_text(json.dumps({"bomFormat": "CycloneDX", "vulnerabilities": [node]}), encoding="utf-8")
    return path


# ported: VulnerabilityTriageTests.statementsBootUiCannotMapAreNeitherAppliedNorOverwritten
@pytest.mark.parametrize(
    "analysis",
    [
        {"state": "false_positive", "justification": ""},
        {"state": "false_positive", "justification": " "},
        {"state": "exploitable", "justification": "", "response": ["will_not_fix"]},
        {"state": "exploitable", "justification": " "},
        {"state": "false_positive", "justification": None},
    ],
)
def test_statement_with_a_justification_its_state_forbids_is_not_applied(tmp_path, analysis):
    store = CycloneDxVexFile(_statements(tmp_path, analysis=analysis))

    assert store.decisions() == {}


# As CycloneDxVexFile.Statements in BootUI: an affects value that is not a list is skipped.
@pytest.mark.parametrize("affects", [5, "widget", None])
def test_statement_whose_affects_is_not_a_list_is_skipped(tmp_path, affects):
    store = CycloneDxVexFile(_statements(tmp_path, analysis={"state": "exploitable"}, affects=affects))
    error = None

    try:
        found = store.decisions()
    except TypeError as exc:
        error, found = exc, None

    assert error is None
    assert found == {}


# As CycloneDxVexFile.set in BootUI: an unchanged decision writes nothing.
def test_repeating_a_decision_leaves_the_file_untouched(tmp_path):
    path = tmp_path / "vex.json"
    store = CycloneDxVexFile(path)
    key = "GHSA-example::pypi:widget"
    store.set(key, VulnerabilityTriage("CONFIRMED"))
    before = path.read_bytes()

    store.set(key, VulnerabilityTriage("CONFIRMED"))

    assert path.read_bytes() == before


# As CycloneDxVexFile.decisions in BootUI: an unreadable document is logged once.
def test_unreadable_document_is_logged_once(tmp_path, caplog):
    path = tmp_path / "vex.json"
    path.write_text("{not json", encoding="utf-8")
    store = CycloneDxVexFile(path)

    with caplog.at_level("WARNING", logger="sharpit"):
        store.decisions()
        store.decisions()

    assert len(caplog.records) == 1
