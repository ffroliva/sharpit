"""Which runs may replace a baseline file, what is said when one may not, and pytest's status in that case."""

from __future__ import annotations

import json

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules

_RUN = ["--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"]
_WRITE = "--sharpit-write-baseline=b.json"
_WORKERS = pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["one-process", "xdist"])


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-process runs below share this process's modules."""
    without_driver_modules(monkeypatch)
    monkeypatch.setenv("SHARPIT_IDENTITY_KEY", "0123456789abcdef" * 4)


def _run(pytester: pytest.Pytester, *extra: str) -> tuple[pytest.RunResult, str]:
    """The result and everything printed, from a run that finds an earlier baseline."""
    (pytester.path / "b.json").write_text("previous", encoding="utf-8")
    result = pytester.runpytest_inprocess(*_RUN, _WRITE, *extra)
    return result, result.stdout.str() + result.stderr.str()


def _baseline(pytester: pytest.Pytester) -> str:
    return (pytester.path / "b.json").read_text(encoding="utf-8")


# --- only a complete run ---------------------------------------------------------------------------------------------


@_WORKERS
def test_a_run_without_tests_keeps_the_baseline(pytester: pytest.Pytester, workers: list[str]) -> None:
    pytester.makepyfile("x = 1")

    result, output = _run(pytester, *workers)

    assert _baseline(pytester) == "previous"
    assert "refusing to write baseline: partial run" in output
    assert result.ret == 5


@_WORKERS
def test_a_run_with_a_module_that_did_not_import_keeps_the_baseline(
    pytester: pytest.Pytester, workers: list[str]
) -> None:
    pytester.makepyfile(test_good="def test_a(): pass", test_broken="import no_such_module_at_all")

    result, output = _run(pytester, "--continue-on-collection-errors", *workers)

    assert _baseline(pytester) == "previous"
    assert "refusing to write baseline: partial run" in output
    assert result.ret == 1


@_WORKERS
def test_a_complete_run_with_failing_and_skipped_tests_writes_the_baseline(
    pytester: pytest.Pytester, workers: list[str]
) -> None:
    pytester.makepyfile(
        test_mixed="import pytest\ndef test_a(): assert False\ndef test_b(): pass\ndef test_c(): pytest.skip('no')",
        test_skipped="import pytest\npytest.importorskip('no_such_module_at_all')\ndef test_d(): pass",
    )

    result, output = _run(pytester, "--continue-on-collection-errors", *workers)

    assert json.loads(_baseline(pytester))["schema"] == "sharpit-baseline/1"
    assert "refusing to write baseline" not in output
    assert result.ret == 1


# --- pytest's own status is kept -------------------------------------------------------------------------------------

_BROKEN_HOOK = "def pytest_runtest_logfinish(nodeid): raise RuntimeError('broken hook')"
_ENDINGS = {
    "exit-with-code-1": ("pytest.exit('stop', returncode=1)", "", 1),
    "exit-with-code-7": ("pytest.exit('stop', returncode=7)", "", 7),
    "exit": ("pytest.exit('stop')", "", 2),
    "internal-error": ("pass", _BROKEN_HOOK, 3),
}


@pytest.mark.parametrize(("body", "conftest", "status"), _ENDINGS.values(), ids=_ENDINGS.keys())
def test_a_refused_baseline_keeps_the_status_pytest_ended_with(
    pytester: pytest.Pytester, body: str, conftest: str, status: int
) -> None:
    pytester.makeconftest(conftest)
    pytester.makepyfile(f"import pytest\ndef test_a(): {body}")

    result, output = _run(pytester)

    assert result.ret == status
    assert "refusing to write baseline: partial run" in output
    assert _baseline(pytester) == "previous"


def test_a_refused_baseline_fails_a_run_that_pytest_passed(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_a(): pass\ndef test_b(): pass")

    result, output = _run(pytester, "-k", "test_a")

    assert result.ret == 4
    assert "refusing to write baseline: partial run" in output


# --- the baseline is the last file written ---------------------------------------------------------------------------


@pytest.mark.parametrize("failing", ["--sharpit-sarif=taken", "--sharpit-report=taken"], ids=["sarif", "report"])
def test_an_output_that_could_not_be_written_keeps_the_baseline(pytester: pytest.Pytester, failing: str) -> None:
    pytester.makepyfile("def test_a(): pass")
    (pytester.path / "taken").mkdir()  # renaming a file over a directory fails

    result, _ = _run(pytester, failing)

    assert _baseline(pytester) == "previous"
    assert result.ret != 0


def test_a_failed_sarif_write_is_named_where_the_baseline_is_refused(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_a(): pass")
    (pytester.path / "taken").mkdir()

    _, output = _run(pytester, "--sharpit-sarif=taken")

    assert "refusing to write baseline: unknown reasons are present" in output
    assert "SARIF write failed" in output


def test_a_refusal_hides_a_secret_in_its_reasons(pytester: pytest.Pytester) -> None:
    value = "sk_" + "live_" + "a1B2" * 6
    pytester.makepyfile("def test_a(): pass")
    (pytester.path / value).mkdir()

    _, output = _run(pytester, f"--sharpit-sarif={value}")

    assert "SARIF write failed" in output
    assert value not in output


def test_a_baseline_that_could_not_be_written_is_named_in_every_report(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_a(): pass")
    (pytester.path / "taken").mkdir()

    result = pytester.runpytest_inprocess(*_RUN, "--sharpit-sarif=out.sarif", "--sharpit-write-baseline=taken")

    log = json.loads((pytester.path / "out.sarif").read_text(encoding="utf-8"))
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert sum("baseline write failed" in warning for warning in log["runs"][0]["properties"]["warnings"]) == 1
    assert sum("baseline write failed" in warning for warning in report["warnings"]) == 1
    assert "baseline write failed" in result.stdout.str()


def test_a_complete_run_writes_the_baseline_beside_the_sarif_log(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_a(): pass")

    result, _ = _run(pytester, "--sharpit-sarif=out.sarif")

    assert json.loads(_baseline(pytester))["findings"] == []
    assert (pytester.path / "out.sarif").is_file()
    assert result.ret == 0
