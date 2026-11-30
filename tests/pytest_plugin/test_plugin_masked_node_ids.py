"""A pytest node id is test-author text: a parametrize value in it is masked in the report and the baseline.

A baseline written with masked node ids still matches the same tests on the next run, and a released baseline that
stores the clear node id as a target keeps matching: entries match by fingerprint, which masking does not change.
"""

from __future__ import annotations

import json
import shutil
from typing import Any

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules

from sharpit.engine.testsession.gates import MAX_QUERIES
from sharpit.engine.testsession.sink import report_masker
from test_masking_corpus import AWS_KEY, GITHUB_TOKEN

PASSWORD = "hunter2secret"
SECRETS = [f"password={PASSWORD}", AWS_KEY]
NODE_IDS = [f"test_a.py::test_q[{secret}]" for secret in SECRETS]
DID_NOT_RUN = "its test did not run"
_RUN = ["--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-max-queries=2", "-q"]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-process runs below share this process's modules."""
    without_driver_modules(monkeypatch)
    monkeypatch.setenv("SHARPIT_IDENTITY_KEY", "0123456789abcdef" * 4)


def _source(queries: int, secrets: list[str] | None = None, name: str = "test_q") -> str:
    return (
        f"import pytest, sqlite3\n@pytest.mark.parametrize('secret', {secrets or SECRETS!r})\ndef {name}(secret):\n"
        f" c=sqlite3.connect(':memory:')\n for _ in range({queries}): c.execute('SELECT 1').fetchone()\n"
    )


def _write_baseline(pytester: pytest.Pytester) -> list[dict[str, Any]]:
    pytester.makepyfile(test_a=_source(3))
    pytester.runpytest_inprocess(*_RUN, "--sharpit-write-baseline=baseline.json", "--sharpit-report=first.json")
    return json.loads((pytester.path / "baseline.json").read_text(encoding="utf-8"))["findings"]


def _rerun(pytester: pytest.Pytester, source: str) -> dict[str, Any]:
    """A run against the baseline in its own process, so no leftover connection makes the SQL verdict incomplete."""
    pytester.makepyfile(test_a=source)
    # an older pytest validates its rewritten-bytecode cache by mtime and size alone: a same-size source written in the
    # same second would run the first run's test
    shutil.rmtree(pytester.path / "__pycache__", ignore_errors=True)
    pytester.runpytest_subprocess(*_RUN, "--sharpit-baseline=baseline.json", "--sharpit-report=report.json")
    return json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]


def _as_released(pytester: pytest.Pytester, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite the baseline as a released version wrote it: clear node ids in targets and messages, no ``owner``."""
    masker = report_masker()
    clear = {masker.mask_text(node): node for node in NODE_IDS}
    for row in rows:
        row.pop("owner", None)
        if row["ruleId"] == MAX_QUERIES:
            row["target"] = clear.get(row["target"], row["target"])
            row["message"] = f"{row['target']}: {row['message']}"
    payload = {"schema": "sharpit-baseline/1", "findings": rows}
    (pytester.path / "baseline.json").write_text(json.dumps(payload), encoding="utf-8")
    assert any(row["target"] in NODE_IDS for row in rows), "the released baseline must hold a clear node id"
    return rows


def test_report_json_holds_no_parametrize_secret(pytester: pytest.Pytester) -> None:
    _write_baseline(pytester)
    text = (pytester.path / "first.json").read_text(encoding="utf-8")
    assert "test_q[" in text, "the run must report the parametrized tests"
    assert PASSWORD not in text
    assert AWS_KEY not in text


def test_written_baseline_holds_no_parametrize_secret(pytester: pytest.Pytester) -> None:
    rows = _write_baseline(pytester)
    text = (pytester.path / "baseline.json").read_text(encoding="utf-8")
    assert any(row["ruleId"] == MAX_QUERIES for row in rows), "the run must baseline max-queries"
    assert PASSWORD not in text
    assert AWS_KEY not in text


def test_masked_baseline_matches_the_same_tests_next_run(pytester: pytest.Pytester) -> None:
    rows = _write_baseline(pytester)
    result = _rerun(pytester, _source(3))
    assert result["existing"] == len(rows)
    assert result["new"] == 0


def test_masked_baseline_proves_a_real_fix(pytester: pytest.Pytester) -> None:
    rows = _write_baseline(pytester)
    result = _rerun(pytester, _source(1))
    assert result["inconclusive"] == 0
    assert result["fixed"] == len(rows)


def test_released_unmasked_baseline_keeps_matching(pytester: pytest.Pytester) -> None:
    rows = _as_released(pytester, _write_baseline(pytester))
    result = _rerun(pytester, _source(3))
    assert result["existing"] == len(rows)
    assert result["new"] == 0


def _sharpit_section(output: str) -> str:
    """sharpit's own terminal summary; pytest's own lines are not sharpit's to mask."""
    return output[output.index("= sharpit:") :]


def test_junit_report_holds_no_parametrize_secret(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_a=_source(3))
    pytester.runpytest_inprocess(*_RUN, "--sharpit-junit=junit.xml")
    text = (pytester.path / "junit.xml").read_text(encoding="utf-8")
    assert MAX_QUERIES in text, "the run must report the max-queries findings"
    assert PASSWORD not in text
    assert AWS_KEY not in text


def test_terminal_summary_holds_no_parametrize_secret(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_a=_source(3))
    section = _sharpit_section(pytester.runpytest_inprocess(*_RUN, "--sharpit-report-only").stdout.str())
    assert "worst tests:" in section, "the summary must list the worst tests"
    assert PASSWORD not in section
    assert AWS_KEY not in section


def test_deleted_test_is_not_fixed_by_a_test_whose_masked_id_is_the_same(pytester: pytest.Pytester) -> None:
    # both ids mask to the same text: the owner is the clear id's digest, so the other test cannot stand in for it
    pytester.makepyfile(test_a=_source(3, [AWS_KEY]))
    pytester.runpytest_inprocess(*_RUN, "--sharpit-write-baseline=baseline.json")
    (pytester.path / "test_a.py").unlink()
    pytester.makepyfile(test_b=_source(1, [GITHUB_TOKEN], "test_other"))
    pytester.runpytest_subprocess(*_RUN, "--sharpit-baseline=baseline.json", "--sharpit-report=report.json")
    result = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]
    assert result["fixed"] == 0
    assert {item["reason"] for item in result["inconclusiveFindings"]} == {DID_NOT_RUN}


def test_report_only_counts_each_test_whose_masked_id_is_the_same(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_a=_source(3, [AWS_KEY, AWS_KEY[:-1] + "Q"]))
    output = pytester.runpytest_inprocess(*_RUN, "--sharpit-report-only").stdout.str()
    assert "sharpit report-only: 2 tests would fail" in output


def test_rewriting_a_released_baseline_of_deleted_tests_keeps_its_rows_masked(pytester: pytest.Pytester) -> None:
    rows = _as_released(pytester, _write_baseline(pytester))
    pytester.makepyfile(test_a="def test_other(): pass\n")
    pytester.runpytest_inprocess(*_RUN, "--sharpit-baseline=baseline.json", "--sharpit-write-baseline=baseline.json")
    text = (pytester.path / "baseline.json").read_text(encoding="utf-8")
    kept = json.loads(text)["findings"]
    assert [row["fingerprint"] for row in kept] == sorted(row["fingerprint"] for row in rows)
    assert PASSWORD not in text
    assert AWS_KEY not in text
