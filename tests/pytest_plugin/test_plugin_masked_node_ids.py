"""A pytest node id is test-author text: a parametrize value in it is masked in the report and the baseline.

A baseline written with masked node ids still matches the same tests on the next run, and a baseline written before
node ids were masked (owner digest of the clear node id, clear target) keeps matching and proving fixes.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules

from sharpit.engine.testsession.baseline import owner_of
from sharpit.engine.testsession.gates import MAX_QUERIES
from sharpit.engine.testsession.sink import report_masker
from test_masking_corpus import AWS_KEY

PASSWORD = "hunter2secret"
SECRETS = [f"password={PASSWORD}", AWS_KEY]
NODE_IDS = [f"test_a.py::test_q[{secret}]" for secret in SECRETS]
_RUN = ["--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-max-queries=2", "-q"]
DID_NOT_RUN = "its test did not run"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-process runs below share this process's modules."""
    without_driver_modules(monkeypatch)
    monkeypatch.setenv("SHARPIT_IDENTITY_KEY", "0123456789abcdef" * 4)


def _source(queries: int) -> str:
    return (
        f"import pytest, sqlite3\n@pytest.mark.parametrize('secret', {SECRETS!r})\ndef test_q(secret):\n"
        f" c=sqlite3.connect(':memory:')\n for _ in range({queries}): c.execute('SELECT 1').fetchone()\n"
    )


def _write_baseline(pytester: pytest.Pytester) -> list[dict[str, Any]]:
    pytester.makepyfile(test_a=_source(3))
    pytester.runpytest_inprocess(*_RUN, "--sharpit-write-baseline=baseline.json", "--sharpit-report=first.json")
    return json.loads((pytester.path / "baseline.json").read_text(encoding="utf-8"))["findings"]


def _rerun(pytester: pytest.Pytester, source: str) -> dict[str, Any]:
    """A run against the baseline in its own process, so no leftover connection makes the SQL verdict incomplete."""
    pytester.makepyfile(test_a=source)
    pytester.runpytest_subprocess(*_RUN, "--sharpit-baseline=baseline.json", "--sharpit-report=report.json")
    return json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]


def _as_legacy(pytester: pytest.Pytester, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite the baseline as a version that stored clear targets and the owner digest of the clear node id."""
    masker = report_masker()
    clear = {owner_of(masker.mask_text(node)): node for node in NODE_IDS}
    for row in rows:
        node = clear.get(row["owner"])
        if node is None:
            continue
        row["owner"] = hashlib.sha256(node.encode("utf-8")).hexdigest()[:16]
        if row["ruleId"] == MAX_QUERIES:
            row["target"] = node
    payload = {"schema": "sharpit-baseline/1", "findings": rows}
    (pytester.path / "baseline.json").write_text(json.dumps(payload), encoding="utf-8")
    assert any(row["target"] in NODE_IDS for row in rows), "the legacy baseline must hold a clear node id"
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


def test_legacy_unmasked_baseline_keeps_matching(pytester: pytest.Pytester) -> None:
    rows = _as_legacy(pytester, _write_baseline(pytester))
    result = _rerun(pytester, _source(3))
    assert result["existing"] == len(rows)
    assert result["new"] == 0


def test_legacy_unmasked_baseline_proves_a_real_fix(pytester: pytest.Pytester) -> None:
    rows = _as_legacy(pytester, _write_baseline(pytester))
    result = _rerun(pytester, _source(1))
    assert result["inconclusive"] == 0
    assert result["fixed"] == len(rows)


def test_legacy_unmasked_baseline_entry_of_a_deleted_test_is_not_fixed(pytester: pytest.Pytester) -> None:
    rows = _as_legacy(pytester, _write_baseline(pytester))
    result = _rerun(pytester, "def test_other(): pass\n")
    assert result["fixed"] == 0
    assert {item["reason"] for item in result["inconclusiveFindings"]} == {DID_NOT_RUN}
    assert len(result["inconclusiveFindings"]) == len(rows)
