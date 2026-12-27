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


def _run(
    pytester: pytest.Pytester, body: str, *args: str, ini: str = INI, own_process: bool = False
) -> tuple[Any, list[dict[str, Any]]]:
    pytester.makeini(ini)
    shutil.rmtree(pytester.path / "__pycache__", ignore_errors=True)
    pytester.makepyfile(test_app=f"VALUE = {SECRET!r}\n{body}")
    run = pytester.runpytest_subprocess if own_process else pytester.runpytest_inprocess
    result = run("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", *args)
    if not (report := pytester.path / "report.json").exists():
        return result, []
    raw = report.read_text(encoding="utf-8")
    findings = [f for f in json.loads(raw)["findings"] if f["ruleId"] == "sharpit.secret-output"]
    assert SECRET not in raw
    return result, findings


def _fixture(body: str, scope: str = "function") -> str:
    tests = "def test_a(app): pass\n" + ("def test_b(app): pass\n" if scope == "module" else "")
    return f"@pytest.fixture(scope={scope!r})\ndef app():\n    print('x'); {body}\n{tests}"


CATCH = "    try: raise ValueError(VALUE)\n    except ValueError: logging.getLogger('app').exception('failed')"
ONCE = "seen = []\ndef test_a():\n    seen.append(1)\n    if len(seen) == 1: raise OSError(print(VALUE))"
XFAIL = "@pytest.mark.xfail\ndef test_a(): print(VALUE); assert 0"
REPORT_ONLY = "--sharpit-report-only"
# name -> body, options, pytest's outcomes, and the finding of each test and stream
CASES: dict[str, tuple[str, str, str, list[str]]] = {
    "a log record": ("def test_a(): logging.getLogger('app').warning('x %s', VALUE)", "", "failed", ["a log"]),
    "a logged traceback": (f"def test_a():\n{CATCH}", "", "failed", ["a log"]),
    "stdout, twice": ("def test_a(): print(VALUE); print(VALUE)", "", "failed", ["a stdout"]),
    "both streams": ("def test_a(): print(VALUE); sys.stderr.write(VALUE)", "", "failed", ["a stderr", "a stdout"]),
    "other output": ("def test_a(): print('api-token: ***')", "", "passed", []),
    "report only": ("def test_a(): print(VALUE)", REPORT_ONLY, "passed", ["a stdout"]),
    "a worker": ("def test_a(): print(VALUE)", "-n1", "failed", ["a stdout"]),
    "a passing setup": (_fixture("print(VALUE)"), "", "failed", ["a stdout"]),
    "a setup that skips": (_fixture("print(VALUE); pytest.skip()"), "", "errors", ["a stdout"]),
    "a setup that fails": (_fixture("print(VALUE); raise OSError"), "", "errors", ["a stdout"]),
    "a setup that fails, report only": (_fixture("print(VALUE); raise OSError"), REPORT_ONLY, "errors", ["a stdout"]),
    "a failing teardown": (_fixture("yield; print(VALUE); raise OSError"), "", "passed errors", []),
    "a shared fixture": (_fixture("print(VALUE)", "module"), "", "failed passed", ["a stdout"]),
    "an expected failure": (XFAIL, "", "failed", ["a stdout"]),
    "an expected failure, report only": (XFAIL, REPORT_ONLY, "xfailed", ["a stdout"]),
    "a clean rerun": (ONCE, "--reruns=1", "passed", []),
}


@pytest.mark.parametrize("case", CASES)
def test_which_output_is_read_and_which_test_is_blamed(pytester: pytest.Pytester, case: str) -> None:
    body, option, outcomes, blamed = CASES[case]
    result, findings = _run(pytester, f"import logging, pytest, sys\n{body}\n", *option.split())
    counts = result.parseoutcomes()
    assert {name: counts.get(name) for name in outcomes.split()} == dict.fromkeys(outcomes.split(), 1)
    found = sorted(f"{finding['testNodeId'].rpartition('_')[2]} {finding['target']}" for finding in findings)
    if "a log" in blamed:  # a handler that another test left on the root logger repeats the line on stderr
        found = [line for line in found if line != "a stderr"]
    assert found == blamed
    assert all("'api-token'" in finding["message"] for finding in findings)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["gates"]["secretOutput"] is True
    if outcomes == "errors":
        assert [test["outcome"] for test in report["tests"]] == ["error"]
    assert [line for line in result.stdout.lines if line.startswith("sharpit checked:") and "secret-output" in line]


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
        ([f"bearer token={SECRET}"], "line 1"),
        (["a=made\\up-token-0123456789"], "a backslash"),
        (["a=erfundenes-wört-0123456789"], "non-ASCII"),
    ],
)
def test_a_bad_declaration_is_refused_without_its_value(pytester: pytest.Pytester, lines: list[str], says: str) -> None:
    body = "".join(f"    {line}\n" for line in lines)
    result, _ = _run(pytester, "def test_a(): pass\n", ini=f"[pytest]\nsharpit_canaries =\n{body}")
    shown = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "sharpit_canaries" in shown
    assert says in shown
    assert not [part for part in (SECRET, "abc123", "0123456789") if part in shown]


OPTIONS = ("-s", "-pno:logging", "-pno:capture", "-pno:logging-plugin", "-pno:capturemanager")


@pytest.mark.parametrize("missing", [*OPTIONS, "logging-plugin", "capturemanager"])
def test_a_run_without_captured_output_is_refused(pytester: pytest.Pytester, missing: str) -> None:
    """Switched off by an option, or a plugin that a conftest unregisters: nothing would be checked."""
    options = [missing] if missing in OPTIONS else []
    if not options:
        unregister = f"config.pluginmanager.unregister(name={missing!r})"
        hook = f"@pytest.hookimpl(trylast=True)\ndef pytest_configure(config): {unregister}"
        pytester.makeconftest(f"import pytest\n{hook}\n")
    result, _ = _run(pytester, "def test_a(): pass\n", *options, own_process=True)
    shown = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "sharpit_canaries" in shown
    assert missing.removeprefix("-p") in shown


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="[tool.pytest] needs pytest 9")
def test_a_setting_of_the_wrong_type_is_refused_without_its_value(pytester: pytest.Pytester) -> None:
    pytester.makepyprojecttoml(f'[tool.pytest]\nsharpit_canaries = "api-token={SECRET}"\n')
    pytester.makepyfile("def test_a(): pass\n")
    result = pytester.runpytest_inprocess("--sharpit", "--sharpit-no-advisors")
    shown = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "must be a list" in shown
    assert SECRET not in shown


def test_facts_of_an_earlier_worker_still_load() -> None:
    data = PhaseFacts(secret_outputs=[("api-token", "log")]).to_json()
    assert PhaseFacts.from_json(json.loads(json.dumps(data))).secret_outputs == [("api-token", "log")]
    assert PhaseFacts.from_json(PhaseFacts().to_json()).secret_outputs == []


def test_xdist_flaky_rerun_keeps_baselined_secret_output_inconclusive(pytester: pytest.Pytester) -> None:
    worker = ("-n1", "--reruns=1")
    _run(pytester, "def test_a(): print(VALUE)\n", *worker, REPORT_ONLY, "--sharpit-write-baseline=old.json")
    result, _ = _run(pytester, ONCE, *worker, "--sharpit-baseline=old.json")
    assert result.ret == 0
    compared = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]
    assert compared["fixed"] == 0
    assert [row["reason"] for row in compared["inconclusiveFindings"]] == ["its test still shows it outside the gate"]


def test_plugin_options_repr_hides_declared_secrets(pytester: pytest.Pytester) -> None:
    pytester.makeini(INI)
    resolved = plugin_options.resolve(pytester.parseconfig("--sharpit"))
    assert resolved.canaries == (("api-token", SECRET),)
    assert SECRET not in repr(resolved)


def test_leaks_ignores_non_captured_report_sections() -> None:
    sections = [("Custom", SECRET), ("Other info", SECRET), ("Captured stdout call", SECRET)]
    found = secret_output.leaks(SimpleNamespace(sections=sections), (("api-token", SECRET),))
    assert found == [("api-token", "stdout")]


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="builtin subtests needs pytest 9")
def test_subtest_output_is_not_read_while_outer_call_output_is(pytester: pytest.Pytester) -> None:
    body = """def test_a(subtests):
    with subtests.test(i=1): print(VALUE)
def test_b(subtests):
    with subtests.test(i=1): print('ok')
    print(VALUE)
"""
    result, findings = _run(pytester, body)
    assert result.ret == 1
    assert len(findings) == 1
    assert findings[0]["testNodeId"].endswith("::test_b")


def test_a_passed_setup_is_not_searched(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(secret_output, "leaks", lambda report, *_: seen.append(report.when) or [])
    _run(pytester, "def test_ok(): pass\n")
    assert seen == ["call"]
    _run(pytester, "import pytest\n" + _fixture("raise OSError"))
    assert seen == ["call", "setup"]
