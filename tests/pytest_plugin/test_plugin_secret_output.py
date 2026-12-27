"""``sharpit.secret-output``: a declared made-up secret in a test's output fails that test (issue 488)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from sharpit.engine.testsession.facts import PhaseFacts

SECRET = "made-up-token-0123456789"
INI = f"[pytest]\nsharpit_canaries =\n    api-token={SECRET}\n"
SINKS = {
    "log": "import logging\ndef test_a():\n    logging.getLogger('app').warning('header %s', VALUE)\n",
    "log-traceback": (
        "import logging\ndef test_a():\n    try: raise ValueError('header ' + VALUE)\n"
        "    except ValueError: logging.getLogger('app').exception('request failed')\n"
    ),
    "stdout": "def test_a():\n    print('header', VALUE)\n    print('again', VALUE)\n",
    "stderr": "import sys\ndef test_a():\n    print(VALUE, file=sys.stderr)\n",
    "stdout-setup": ("import pytest\n@pytest.fixture\ndef client(): print(VALUE)\ndef test_a(client): pass\n"),
}


def _run(
    pytester: pytest.Pytester, body: str, *args: str, ini: str = INI, own_process: bool = False
) -> tuple[Any, list[dict[str, Any]]]:
    pytester.makeini(ini)
    pytester.makepyfile(f"VALUE = {SECRET!r}\n{body}")
    run = pytester.runpytest_subprocess if own_process else pytester.runpytest_inprocess
    result = run("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", *args)
    report = pytester.path / "report.json"
    if not report.exists():
        return result, []
    data = json.loads(report.read_text(encoding="utf-8"))
    findings = [f for f in data["findings"] if f["ruleId"] == "sharpit.secret-output"]
    assert SECRET not in json.dumps(findings)
    return result, findings


@pytest.mark.parametrize("case", SINKS)
def test_a_declared_secret_in_the_output_fails_the_test(pytester: pytest.Pytester, case: str) -> None:
    result, findings = _run(pytester, SINKS[case])
    result.assert_outcomes(failed=1)
    # A log handler left on the root logger by another test repeats a log line on stderr: a second, true finding.
    [finding] = [f for f in findings if f"the test's {case.split('-')[0]} output" in f["message"]]
    assert "'api-token'" in finding["message"]
    lines = [x for x in result.outlines if x.startswith("sharpit: sharpit.secret-output")]
    assert lines
    assert SECRET not in "".join(lines)


def test_each_sink_is_its_own_finding(pytester: pytest.Pytester) -> None:
    _, findings = _run(pytester, "import sys\ndef test_a():\n    print(VALUE); print(VALUE, file=sys.stderr)\n")
    assert len({f["fingerprint"] for f in findings}) == 2


def test_other_output_passes_and_the_summary_names_the_gate(pytester: pytest.Pytester) -> None:
    result, findings = _run(pytester, "def test_a():\n    print('api-token: ***')\n")
    result.assert_outcomes(passed=1)
    assert findings == []
    assert "sharpit.secret-output" in result.stdout.str()


def test_nothing_declared_checks_nothing_and_does_not_claim_to(pytester: pytest.Pytester) -> None:
    result, findings = _run(pytester, "def test_a():\n    print(VALUE)\n", ini="[pytest]\n")
    result.assert_outcomes(passed=1)
    assert findings == []
    assert "sharpit.secret-output" not in result.stdout.str()


def test_report_only_lists_the_finding_and_passes(pytester: pytest.Pytester) -> None:
    result, findings = _run(pytester, "def test_a():\n    print(VALUE)\n", "--sharpit-report-only")
    result.assert_outcomes(passed=1)
    assert len(findings) == 1


def test_a_run_that_declares_nothing_does_not_call_an_old_finding_fixed(pytester: pytest.Pytester) -> None:
    body = "def test_a():\n    print(VALUE)\n"
    # In its own process: a database driver another test imported makes sharpit refuse to write a baseline.
    _run(pytester, body, "--sharpit-report-only", "--sharpit-write-baseline=old.json", own_process=True)
    result, _ = _run(pytester, body, "--sharpit-baseline=old.json", ini="[pytest]\n", own_process=True)
    result.assert_outcomes(passed=1)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 0


def test_a_worker_reports_it_too(pytester: pytest.Pytester) -> None:
    result, findings = _run(pytester, "def test_a():\n    print(VALUE)\n", "-n", "1")
    result.assert_outcomes(failed=1)
    assert len(findings) == 1


def test_an_entry_of_a_label_no_longer_declared_is_not_fixed(pytester: pytest.Pytester) -> None:
    body = "def test_a():\n    print(VALUE)\n"
    _run(pytester, body, "--sharpit-report-only", "--sharpit-write-baseline=old.json", own_process=True)
    other = "[pytest]\nsharpit_canaries =\n    db-password=another-made-up-value\n"
    _run(pytester, body, "--sharpit-baseline=old.json", ini=other, own_process=True)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 0


def test_an_entry_whose_secret_is_gone_is_fixed(pytester: pytest.Pytester) -> None:
    _run(
        pytester,
        "def test_a():\n    print(VALUE)\n",
        "--sharpit-report-only",
        "--sharpit-write-baseline=old.json",
        own_process=True,
    )
    _run(pytester, "def test_a():\n    print('***')\n", "--sharpit-baseline=old.json", own_process=True)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 1


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        ([SECRET], "line 1"),
        ([f"={SECRET}"], "line 1"),
        (["short=abc123"], "at least 12"),
        ([f"{SECRET}=="], "at least 12"),
        ([f'a="{SECRET}"'], "a comment, a quote"),
        ([f"a={SECRET}  # fake server"], "a comment, a quote"),
        ([f"a={SECRET}", f"a={SECRET}x"], "twice"),
    ],
)
def test_a_bad_declaration_is_refused_without_its_value(pytester: pytest.Pytester, lines: list[str], says: str) -> None:
    body = "".join(f"    {line}\n" for line in lines)
    result, _ = _run(pytester, "def test_a(): pass\n", ini=f"[pytest]\nsharpit_canaries =\n{body}")
    shown = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "sharpit_canaries" in shown
    assert says in shown
    assert SECRET not in shown
    assert "abc123" not in shown


def test_no_capture_is_refused_because_nothing_would_be_checked(pytester: pytest.Pytester) -> None:
    result, _ = _run(pytester, "def test_a():\n    print('x')\n", "-s")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "sharpit_canaries" in result.stdout.str() + result.stderr.str()


@pytest.mark.parametrize("plugin", ["no:logging", "no:capture"])
def test_a_blocked_capture_plugin_is_refused_too(pytester: pytest.Pytester, plugin: str) -> None:
    result, _ = _run(pytester, "def test_a(): pass\n", "-p", plugin, own_process=True)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert plugin in result.stdout.str() + result.stderr.str()


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="[tool.pytest] needs pytest 9")
def test_a_setting_of_the_wrong_type_is_refused_without_its_value(pytester: pytest.Pytester) -> None:
    pytester.makepyprojecttoml(f'[tool.pytest]\nsharpit_canaries = "api-token={SECRET}"\n')
    pytester.makepyfile("def test_a(): pass\n")
    result = pytester.runpytest_inprocess("--sharpit", "--sharpit-no-advisors")
    shown = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "must be a list" in shown
    assert SECRET not in shown


@pytest.mark.parametrize("ending", ["pytest.skip('no database')", "raise OSError('no database')"])
def test_setup_output_is_read_when_the_test_never_runs(pytester: pytest.Pytester, ending: str) -> None:
    body = f"import pytest\n@pytest.fixture\ndef app():\n    print(VALUE)\n    {ending}\ndef test_a(app): pass\n"
    result, findings = _run(pytester, body)
    result.assert_outcomes(errors=1)
    assert len(findings) == 1


def test_a_setup_error_keeps_its_outcome_in_report_only_mode(pytester: pytest.Pytester) -> None:
    body = "import pytest\n@pytest.fixture\ndef app():\n    print(VALUE)\n    raise OSError\ndef test_a(app): pass\n"
    _, findings = _run(pytester, body, "--sharpit-report-only")
    assert len(findings) == 1
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert [t["outcome"] for t in report["tests"]] == ["error"]


@pytest.mark.parametrize(
    "line",
    [
        "bearer token=made-up-token-0123456789",
        'a=made"up"token-0123456789',
        "a=made\\\\up-token-0123456789",
        "a=erfundenes-wört-0123456789",
    ],
)
def test_a_declaration_the_search_would_miss_is_refused(pytester: pytest.Pytester, line: str) -> None:
    result, _ = _run(pytester, "def test_a(): pass\n", ini=f"[pytest]\nsharpit_canaries =\n    {line}\n")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    shown = result.stdout.str() + result.stderr.str()
    assert "line 1" in shown
    assert "0123456789" not in shown


def test_a_clean_rerun_is_not_blamed_for_the_first_attempt(pytester: pytest.Pytester) -> None:
    body = "seen = []\ndef test_a():\n    seen.append(1)\n    if len(seen) == 1:\n        raise OSError(print(VALUE))\n"
    result, findings = _run(pytester, body, "--reruns=1")
    assert result.ret == pytest.ExitCode.OK
    assert findings == []


def test_facts_of_an_earlier_worker_still_load() -> None:
    data = PhaseFacts(secret_outputs=[("api-token", "log")]).to_json()
    assert PhaseFacts.from_json(json.loads(json.dumps(data))).secret_outputs == [("api-token", "log")]
    del data["secretOutputs"]
    assert PhaseFacts.from_json(data).secret_outputs == []
