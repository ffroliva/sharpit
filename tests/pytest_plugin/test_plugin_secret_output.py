"""``sharpit.secret-output``: a declared made-up secret in a test's output fails that test (issue 488)."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.testsession.facts import PhaseFacts
from sharpit.pytest_plugin import options as plugin_options
from sharpit.pytest_plugin import secret_output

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
    shutil.rmtree(pytester.path / "__pycache__", ignore_errors=True)
    pytester.makepyfile(test_app=f"VALUE = {SECRET!r}\n{body}")
    run = pytester.runpytest_subprocess if own_process else pytester.runpytest_inprocess
    result = run("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", *args)
    report = pytester.path / "report.json"
    if not report.exists():
        return result, []
    raw = report.read_text(encoding="utf-8")
    data = json.loads(raw)
    findings = [f for f in data["findings"] if f["ruleId"] == "sharpit.secret-output"]
    assert SECRET not in raw
    return result, findings


@pytest.mark.parametrize("case", SINKS)
def test_a_declared_secret_in_the_output_fails_the_test(pytester: pytest.Pytester, case: str) -> None:
    result, findings = _run(pytester, SINKS[case])
    result.assert_outcomes(failed=1)
    # A log handler left on the root logger by another test repeats a log line on stderr: a second, true finding.
    [finding] = [f for f in findings if f"the test's {case.split('-')[0]} output" in f["message"]]
    assert "'api-token'" in finding["message"]
    lines = [x for x in result.outlines if x.startswith("sharpit:")]
    assert any("sharpit.secret-output" in line for line in lines)
    assert SECRET not in "\n".join(lines)
    assert SECRET not in _sharpit_summary(result.stdout.str())


def test_each_sink_is_its_own_finding(pytester: pytest.Pytester) -> None:
    _, findings = _run(pytester, "import sys\ndef test_a():\n    print(VALUE); print(VALUE, file=sys.stderr)\n")
    assert len({f["fingerprint"] for f in findings}) == 2


def test_other_output_passes_and_the_summary_names_the_gate(pytester: pytest.Pytester) -> None:
    result, findings = _run(pytester, "def test_a():\n    print('api-token: ***')\n", "--sharpit-sarif=out.sarif")
    result.assert_outcomes(passed=1)
    assert findings == []
    lines = result.stdout.lines
    checked = next(line for line in lines if line.startswith("sharpit checked:"))
    not_checked = next(line for line in lines if line.startswith("sharpit did not check:"))
    assert "sharpit.secret-output" in checked
    assert "sharpit.secret-output" not in not_checked
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    sarif = json.loads((pytester.path / "out.sarif").read_text(encoding="utf-8"))
    assert report["gates"].get("secretOutput") is True
    assert sarif["runs"][0]["properties"].get("gatesNotChecked") == []


def test_nothing_declared_checks_nothing_and_does_not_claim_to(pytester: pytest.Pytester) -> None:
    result, findings = _run(
        pytester, "def test_a():\n    print(VALUE)\n", "--sharpit-sarif=out.sarif", ini="[pytest]\n"
    )
    result.assert_outcomes(passed=1)
    assert findings == []
    lines = result.stdout.lines
    checked = next(line for line in lines if line.startswith("sharpit checked:"))
    not_checked = next(line for line in lines if line.startswith("sharpit did not check:"))
    assert "sharpit.secret-output" not in checked
    assert "sharpit.secret-output" in not_checked
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    sarif = json.loads((pytester.path / "out.sarif").read_text(encoding="utf-8"))
    assert report["gates"].get("secretOutput") is False
    assert sarif["runs"][0]["properties"].get("gatesNotChecked") == [
        {"gate": "sharpit.secret-output", "status": None, "reason": None}
    ]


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


@pytest.mark.parametrize("plugin", ["no:logging", "no:capture", "no:logging-plugin", "no:capturemanager"])
def test_a_blocked_capture_plugin_is_refused_too(pytester: pytest.Pytester, plugin: str) -> None:
    result, _ = _run(pytester, "def test_a(): pass\n", "-p", plugin, own_process=True)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert plugin in result.stdout.str() + result.stderr.str()


@pytest.mark.parametrize("plugin", ["logging-plugin", "capturemanager"])
def test_an_unregistered_capture_or_logging_plugin_is_refused_at_session_start(
    pytester: pytest.Pytester, plugin: str
) -> None:
    pytester.makeconftest(
        f"import pytest\n"
        f"@pytest.hookimpl(trylast=True)\n"
        f"def pytest_configure(config):\n"
        f"    config.pluginmanager.unregister(name={plugin!r})\n"
    )
    result, _ = _run(pytester, "def test_a(): pass\n", own_process=True)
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


def test_a_setup_error_keeps_its_outcome_in_gate_mode(pytester: pytest.Pytester) -> None:
    body = "import pytest\n@pytest.fixture\ndef app():\n    print(VALUE)\n    raise OSError\ndef test_a(app): pass\n"
    result, findings = _run(pytester, body)
    result.assert_outcomes(errors=1)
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


_DUMP_WORKER_FACTS = (
    "import json\n"
    "from pathlib import Path\n"
    "def pytest_testnodedown(node, error):\n"
    "    if 'sharpit' in node.workeroutput:\n"
    "        Path('worker-facts.json').write_text(json.dumps(node.workeroutput['sharpit']), encoding='utf-8')\n"
)


def _sharpit_summary(stdout: str) -> str:
    """sharpit's own terminal summary block, excluding pytest's own failure summary after it."""
    body = stdout[stdout.index("= sharpit:") :]
    return body.partition("\n===")[0]


def _assert_all_outputs_clean(pytester: pytest.Pytester, result: pytest.RunResult, expected_rule: str) -> None:
    report_text = (pytester.path / "report.json").read_text(encoding="utf-8")
    junit_text = (pytester.path / "junit.xml").read_text(encoding="utf-8")
    sarif_text = (pytester.path / "out.sarif").read_text(encoding="utf-8")
    baseline_text = (pytester.path / "base.json").read_text(encoding="utf-8")
    facts_text = (pytester.path / "worker-facts.json").read_text(encoding="utf-8")
    assert expected_rule in report_text
    assert expected_rule in junit_text
    assert expected_rule in sarif_text
    assert expected_rule in baseline_text
    assert expected_rule in facts_text
    assert SECRET not in report_text
    assert SECRET not in junit_text
    assert SECRET not in sarif_text
    assert SECRET not in baseline_text
    assert SECRET not in facts_text
    sharpit_lines = [line for line in result.outlines if line.startswith("sharpit:")]
    assert sharpit_lines
    assert SECRET not in "\n".join(sharpit_lines)
    assert SECRET not in _sharpit_summary(result.stdout.str())


def test_declared_secret_in_exception_never_reaches_any_output(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_DUMP_WORKER_FACTS)
    result, _ = _run(
        pytester,
        SINKS["log-traceback"],
        "-n",
        "1",
        "--sharpit-junit=junit.xml",
        "--sharpit-sarif=out.sarif",
        "--sharpit-write-baseline=base.json",
        own_process=True,
    )
    assert result.ret == 1
    _assert_all_outputs_clean(pytester, result, "sharpit.exception")
    quiet, _ = _run(pytester, SINKS["log-traceback"], "-q", "--sharpit-report-only", own_process=True)
    assert quiet.ret == 0
    assert SECRET not in quiet.stdout.str() + quiet.stderr.str()


def test_declared_secret_in_parametrized_id_never_reaches_any_output(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_DUMP_WORKER_FACTS)
    body = (
        "import pytest, sqlite3\n"
        "@pytest.mark.parametrize('secret', [VALUE])\n"
        "def test_a(secret):\n"
        "    sqlite3.connect(':memory:').execute('SELECT 1').fetchone()\n"
        "    print(secret)\n"
    )
    result, _ = _run(
        pytester,
        body,
        "-n",
        "1",
        "--sharpit-max-queries=0",
        "--sharpit-junit=junit.xml",
        "--sharpit-sarif=out.sarif",
        "--sharpit-write-baseline=base.json",
        own_process=True,
    )
    assert result.ret == 1
    assert "test_a[" in (pytester.path / "report.json").read_text(encoding="utf-8")
    _assert_all_outputs_clean(pytester, result, "sharpit.max-queries")
    quiet, _ = _run(pytester, body, "-q", "--sharpit-max-queries=0", "--sharpit-report-only", own_process=True)
    assert quiet.ret == 0
    assert "test_a[" in quiet.stdout.str()
    assert SECRET not in quiet.stdout.str() + quiet.stderr.str()


def test_parametrized_secret_baseline_matches_the_same_test_between_runs(pytester: pytest.Pytester) -> None:
    leaking = "import pytest\n@pytest.mark.parametrize('secret', [VALUE])\ndef test_a(secret):\n    print(secret)\n"
    clean = "import pytest\n@pytest.mark.parametrize('secret', [VALUE])\ndef test_a(secret):\n    print('***')\n"
    _run(pytester, leaking, "-n", "1", "--sharpit-report-only", "--sharpit-write-baseline=base.json", own_process=True)
    assert SECRET not in (pytester.path / "base.json").read_text(encoding="utf-8")
    again, _ = _run(pytester, leaking, "-n", "1", "--sharpit-baseline=base.json", own_process=True)
    again.assert_outcomes(passed=1)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["existing"] == 1
    assert report["baseline"]["new"] == 0
    fixed, _ = _run(pytester, clean, "-n", "1", "--sharpit-baseline=base.json", own_process=True)
    fixed.assert_outcomes(passed=1)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 1
    assert report["baseline"]["inconclusive"] == 0


def test_shared_fixture_leak_moving_to_another_test_is_inconclusive_not_fixed(pytester: pytest.Pytester) -> None:
    fixture = "import pytest\n@pytest.fixture(scope='module')\ndef client():\n    print(VALUE)\n"
    first_order = f"{fixture}def test_a(client): pass\ndef test_b(client): pass\n"
    second_order = f"{fixture}def test_b(client): pass\ndef test_a(client): pass\n"
    _run(pytester, first_order, "--sharpit-report-only", "--sharpit-write-baseline=old.json", own_process=True)
    result, _ = _run(pytester, second_order, "--sharpit-baseline=old.json", own_process=True)
    assert result.ret == 1
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["new"] == 1
    assert report["baseline"]["fixed"] == 0
    assert report["baseline"]["inconclusive"] == 1


def test_stale_label_in_baseline_leaves_fixed_declared_label_fixed(pytester: pytest.Pytester) -> None:
    both = f"[pytest]\nsharpit_canaries =\n    api-token={SECRET}\n    stale-token=stale-made-up-0123456789\n"
    body = "def test_a():\n    print(VALUE)\n    print('stale-made-up-0123456789')\n"
    _run(pytester, body, "--sharpit-report-only", "--sharpit-write-baseline=old.json", ini=both, own_process=True)
    result, _ = _run(
        pytester, "def test_a():\n    print('***')\n", "--sharpit-baseline=old.json", ini=INI, own_process=True
    )
    result.assert_outcomes(passed=1)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 1
    assert report["baseline"]["inconclusive"] == 1


def test_xdist_flaky_rerun_keeps_baselined_secret_output_inconclusive(pytester: pytest.Pytester) -> None:
    leaking = "def test_a():\n    print(VALUE)\n"
    flaky = (
        "from pathlib import Path\n"
        "def test_a():\n"
        "    marker = Path('attempt.txt')\n"
        "    if not marker.exists():\n"
        "        marker.write_text('1', encoding='utf-8')\n"
        "        print(VALUE)\n"
        "        raise OSError('transient')\n"
        "    print('***')\n"
    )
    _run(pytester, leaking, "-n", "1", "--sharpit-report-only", "--sharpit-write-baseline=old.json", own_process=True)
    result, _ = _run(pytester, flaky, "-n", "1", "--reruns=1", "--sharpit-baseline=old.json", own_process=True)
    assert result.ret == 0
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["fixed"] == 0
    assert report["baseline"]["inconclusive"] == 1
    assert report["baseline"]["inconclusiveFindings"][0]["reason"] == "its test still shows it outside the gate"


def test_failing_teardown_output_is_not_read(pytester: pytest.Pytester) -> None:
    body = (
        "import pytest\n"
        "@pytest.fixture\n"
        "def fx():\n"
        "    yield\n"
        "    print(VALUE)\n"
        "    raise OSError('teardown boom')\n"
        "def test_a(fx): pass\n"
    )
    result, findings = _run(pytester, body)
    result.assert_outcomes(passed=1, errors=1)
    assert findings == []


def test_plugin_options_repr_hides_declared_secrets(pytester: pytest.Pytester) -> None:
    pytester.makeini(INI)
    resolved = plugin_options.resolve(pytester.parseconfig("--sharpit"))
    assert resolved.canaries == (("api-token", SECRET),)
    assert SECRET not in repr(resolved)


def test_leaks_ignores_non_captured_report_sections() -> None:
    canaries = (("api-token", SECRET),)
    non_captured = SimpleNamespace(sections=[("Custom", SECRET), ("Other info", SECRET)])
    mixed = SimpleNamespace(sections=[("Custom", SECRET), ("Other info", SECRET), ("Captured stdout call", SECRET)])
    assert secret_output.leaks(non_captured, canaries) == []
    assert secret_output.leaks(mixed, canaries) == [("api-token", "stdout")]


def test_an_xfail_test_that_leaks_fails_in_gate_mode_and_records_in_report_only(pytester: pytest.Pytester) -> None:
    body = "import pytest\n@pytest.mark.xfail(reason='expected')\ndef test_a():\n    print(VALUE)\n    assert False\n"
    gated, findings = _run(pytester, body)
    assert gated.ret == 1
    assert len(findings) == 1
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail"
    only, only_findings = _run(pytester, body, "--sharpit-report-only")
    assert only.ret == 0
    only.assert_outcomes(xfailed=1)
    assert len(only_findings) == 1


@pytest.mark.parametrize("scope", ["module", "class"])
def test_module_and_class_fixture_leaks_blame_only_the_first_test(pytester: pytest.Pytester, scope: str) -> None:
    if scope == "module":
        body = (
            "import pytest\n"
            "@pytest.fixture(scope='module')\n"
            "def fx():\n"
            "    print(VALUE)\n"
            "def test_first(fx): pass\n"
            "def test_second(fx): pass\n"
        )
    else:
        body = (
            "import pytest\n"
            "@pytest.fixture(scope='class')\n"
            "def fx():\n"
            "    print(VALUE)\n"
            "class TestSuite:\n"
            "    def test_first(self, fx): pass\n"
            "    def test_second(self, fx): pass\n"
        )
    result, findings = _run(pytester, body)
    result.assert_outcomes(failed=1, passed=1)
    assert len(findings) == 1
    assert findings[0]["testNodeId"].endswith("::test_first")


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="builtin subtests needs pytest 9")
def test_subtest_output_is_not_read_while_outer_call_output_is(pytester: pytest.Pytester) -> None:
    body = (
        "def test_only_subtest(subtests):\n"
        "    with subtests.test(i=1):\n"
        "        print(VALUE)\n"
        "def test_outer_beside_subtest(subtests):\n"
        "    with subtests.test(i=1):\n"
        "        print('ok')\n"
        "    print(VALUE)\n"
    )
    result, findings = _run(pytester, body)
    assert result.ret == 1
    assert len(findings) == 1
    assert findings[0]["testNodeId"].endswith("::test_outer_beside_subtest")


def test_leaks_is_not_called_for_passed_setup_or_teardown(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str]] = []
    real = secret_output.leaks

    def recording(report: Any, canaries: tuple[tuple[str, str], ...], start: int = 0) -> list[tuple[str, str]]:
        seen.append((report.when, report.outcome))
        return real(report, canaries, start)

    monkeypatch.setattr(secret_output, "leaks", recording)
    _run(pytester, "def test_ok(): pass\n")
    assert seen == [("call", "passed")]
    seen.clear()
    _run(
        pytester,
        "import pytest\n@pytest.fixture\ndef broken():\n    raise OSError\ndef test_err(broken): pass\n",
    )
    assert seen == [("setup", "failed")]
