"""A malformed baseline never turns sharpit off: the session runs and reports it as an unknown reason."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from sharpit.engine.testsession import baseline

_BAD = {
    "bad_json": "{not json",
    "wrong_schema": '{"schema":"other/9","findings":[]}',
    "wrong_version": '{"schema":"sharpit-baseline/2","findings":[]}',
    "deeply_nested": "[" * 100_000,
    "repeated_key": '{"schema":"sharpit-baseline/1","findings":[1],"findings":[]}',
    "too_large": '{"schema":"sharpit-baseline/1","findings":[]}'.ljust(1024 * 1024 + 1),
    "empty": "",
}


def _report(pytester: pytest.Pytester) -> dict[str, object]:
    path = pytester.path / "report.json"
    assert path.exists(), "sharpit wrote no report: the bad baseline turned it off"
    return json.loads(path.read_text(encoding="utf-8"))


def _run(pytester: pytest.Pytester, *extra: str) -> tuple[pytest.RunResult, dict[str, object]]:
    pytester.makepyfile("def test_x(): pass")
    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q", *extra
    )
    assert result.ret != 4, "a bad baseline must not be a usage error that stops sharpit"
    return result, _report(pytester)


@pytest.mark.parametrize("content", _BAD.values(), ids=_BAD.keys())
def test_bad_baseline_usage_error_at_session_start(pytester: pytest.Pytester, content: str) -> None:
    (pytester.path / "b.json").write_text(content, encoding="utf-8")
    result, report = _run(pytester, "--sharpit-report-only", "--sharpit-baseline=b.json")
    assert result.ret == 1
    assert any("baseline unusable" in reason for reason in report["unknownReasons"])  # type: ignore[union-attr]


def test_unreadable_baseline_is_unknown(pytester: pytest.Pytester) -> None:
    (pytester.path / "b.json").mkdir()
    result, report = _run(pytester, "--sharpit-report-only", "--sharpit-baseline=b.json")
    assert result.ret == 1
    assert any("baseline unusable" in reason for reason in report["unknownReasons"])  # type: ignore[union-attr]


def test_bad_baseline_fails_a_report_only_run_that_allows_unknown_results(pytester: pytest.Pytester) -> None:
    (pytester.path / "b.json").write_text("[" * 100_000, encoding="utf-8")
    result, report = _run(pytester, "--sharpit-report-only", "--sharpit-allow-unknown", "--sharpit-baseline=b.json")
    assert result.ret == 1
    assert report["baseline"] is None


@pytest.mark.parametrize("content", _BAD.values(), ids=_BAD.keys())
def test_an_unusable_baseline_fails_the_run_also_when_unknown_results_are_allowed(
    pytester: pytest.Pytester, content: str
) -> None:
    (pytester.path / "b.json").write_text(content, encoding="utf-8")
    result, report = _run(pytester, "--sharpit-allow-unknown", "--sharpit-baseline=b.json", "--sharpit-junit=junit.xml")
    assert result.ret == 1
    assert report["status"] == "unknown"
    assert report["baseline"] is None
    status = ET.parse(pytester.path / "junit.xml").getroot().find("testcase[@name='sharpit.status']")
    assert status is not None
    assert status.find("failure") is not None


def test_an_unusable_baseline_stays_a_failure_in_reports_rewritten_after_the_summary_failed(
    pytester: pytest.Pytester,
) -> None:
    (pytester.path / "b.json").write_text(_BAD["bad_json"], encoding="utf-8")
    pytester.makeconftest(
        """
        import pytest
        from sharpit.pytest_plugin import terminal
        _write_summary = terminal._write_summary
        def broken(*args, **kwargs): raise RuntimeError("summary")
        terminal._write_summary = broken
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            terminal._write_summary = _write_summary
        """
    )
    _, report = _run(pytester, "--sharpit-allow-unknown", "--sharpit-baseline=b.json", "--sharpit-junit=junit.xml")
    assert any(source["name"] == "pytest-plugin" for source in report["sources"])  # type: ignore[union-attr, index]
    status = ET.parse(pytester.path / "junit.xml").getroot().find("testcase[@name='sharpit.status']")
    assert status is not None
    assert status.find("failure") is not None


def test_a_missing_baseline_fails_the_run_also_when_unknown_results_are_allowed(pytester: pytest.Pytester) -> None:
    result, report = _run(pytester, "--sharpit-allow-unknown", "--sharpit-baseline=absent.json")
    assert result.ret == 1
    assert any("baseline unusable" in reason for reason in report["unknownReasons"])  # type: ignore[union-attr]


def _run_xdist(pytester: pytest.Pytester) -> tuple[pytest.RunResult, dict[str, object]]:
    """The controller runs in this process and the two workers in their own."""
    pytester.makepyfile("def test_x(): pass\ndef test_y(): pass")
    result = pytester.runpytest_inprocess(
        *("-n", "2", "--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q"),
        *("--sharpit-allow-unknown", "--sharpit-baseline=b.json"),
    )
    return result, _report(pytester)


def test_an_unusable_baseline_fails_an_xdist_run(pytester: pytest.Pytester) -> None:
    (pytester.path / "b.json").write_text(_BAD["bad_json"], encoding="utf-8")
    result, report = _run_xdist(pytester)
    assert result.ret == 1
    assert any("baseline unusable" in reason for reason in report["unknownReasons"])  # type: ignore[union-attr]


def test_a_baseline_only_the_xdist_controller_cannot_read_fails_the_run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    (pytester.path / "b.json").write_text('{"schema":"sharpit-baseline/1","findings":[]}', encoding="utf-8")

    def unreadable(path: Path) -> baseline.Baseline:
        raise ValueError("unreadable here")

    monkeypatch.setattr(baseline, "read", unreadable)  # the controller is this process, the workers are not

    result, report = _run_xdist(pytester)

    assert result.ret == 1
    assert any("unreadable here" in reason for reason in report["unknownReasons"])  # type: ignore[union-attr, attr-defined]


# --- the run says why it failed --------------------------------------------------------------------------------------


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["one-process", "xdist"])
def test_the_reason_of_an_unusable_baseline_is_said_once_everywhere(
    pytester: pytest.Pytester, workers: list[str]
) -> None:
    result, report = _run(
        pytester, "--sharpit-allow-unknown", "--sharpit-baseline=b.json", "--sharpit-sarif=out.sarif", *workers
    )

    log = json.loads((pytester.path / "out.sarif").read_text(encoding="utf-8"))
    said = [line for line in result.outlines if "--sharpit-baseline unusable" in line]
    assert ["b.json" in line for line in said] == [True]
    for warnings in (report["warnings"], log["runs"][0]["properties"]["warnings"]):
        assert sum("--sharpit-baseline unusable" in warning for warning in warnings) == 1  # type: ignore[union-attr]


def test_a_usable_baseline_is_not_called_unusable(pytester: pytest.Pytester) -> None:
    (pytester.path / "b.json").write_text('{"schema":"sharpit-baseline/1","findings":[]}', encoding="utf-8")

    result, report = _run(pytester, "--sharpit-allow-unknown", "--sharpit-baseline=b.json")

    assert result.ret == 0
    assert "baseline unusable" not in result.stdout.str() + json.dumps(report)


def test_no_output_shows_a_value_from_an_unusable_baseline(pytester: pytest.Pytester) -> None:
    value = "sk_" + "live_" + "a1B2" * 6
    row = {"fingerprint": value, "ruleId": value, "target": value, "message": value, "observed": None}
    document = {"schema": "sharpit-baseline/1", "findings": [row, row]}
    (pytester.path / "b.json").write_text(json.dumps(document), encoding="utf-8")

    result, _ = _run(pytester, "--sharpit-baseline=b.json", "--sharpit-junit=junit.xml", "--sharpit-sarif=out.sarif")

    files = [(pytester.path / name).read_text(encoding="utf-8") for name in ("report.json", "junit.xml", "out.sarif")]
    assert [value in text for text in (*files, result.stdout.str(), result.stderr.str())] == [False] * 5
    assert "duplicate fingerprint" in result.stdout.str()
