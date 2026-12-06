from __future__ import annotations

import pytest

pytest_plugins = ["pytester"]

NESTED_FIRST = """
import sqlite3

import pytest


def test_a_runs_pytest_in_this_process(tmp_path):
    (tmp_path / "test_inner.py").write_text("def test_inner():\\n    assert True\\n")
    assert pytest.main([str(tmp_path), "-q", "-p", "no:cacheprovider", "-p", "no:randomly"]) == 0


def test_b_repeats_a_select():
    conn = sqlite3.connect(":memory:")
    for _ in range(10):
        conn.execute("select 1").fetchall()
"""


def test_a_nested_in_process_run_leaves_the_outer_capture_attached(pytester: pytest.Pytester) -> None:
    # issue #342: a test calling pytest.main() in the same process ended capture for the rest of the outer session
    pytester.makepyfile(test_outer=NESTED_FIRST)
    result = pytester.runpytest_subprocess("--sharpit", "-p", "no:randomly", "-p", "no:cacheprovider", timeout=50)
    output = result.stdout.str()
    assert "sharpit.n-plus-one" in output, output
    assert "capture stopped before the session ended" not in output
