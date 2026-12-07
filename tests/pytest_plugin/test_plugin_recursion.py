from __future__ import annotations

import sys

import pytest

pytest_plugins = ["pytester"]

RECURSING_TEST = """
import sqlite3

import pytest


def recurse(conn, depth):
    conn.execute("select 1").fetchall()
    return recurse(conn, depth + 1)


def test_recursing_sql_ends():
    conn = sqlite3.connect(":memory:")
    with pytest.raises(RecursionError):
        recurse(conn, 0)
"""


def test_a_test_recursing_while_running_sql_finishes_with_sharpit(pytester: pytest.Pytester) -> None:
    # issue #343: without --sharpit this run takes seconds; with it the interpreter stalled in the sink's handlers
    pytester.makepyfile(test_rec=RECURSING_TEST)
    output = None
    try:
        result = pytester.runpytest_subprocess(
            "--sharpit", "-q", "-p", "no:randomly", "-p", "no:cacheprovider", timeout=30
        )
        output = result.stdout.str()
    except pytester.TimeoutExpired:
        pass
    assert output is not None, "the recursing test did not finish within 30 s with --sharpit"
    # the repeated SELECT may fail the run on sharpit's N+1 gate; the body itself (pytest.raises) must have held
    assert "DID NOT RAISE" not in output
    assert "1 passed" in output or "sharpit.n-plus-one" in output


def test_a_test_recursing_while_running_sql_finishes_with_sharpit_under_a_sys_monitoring_tracer(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second sys.monitoring tool (coverage's sysmon core) next to sharpit's EXCEPTION_HANDLED one stalled CPython 3.13
    # when a sink failure at the recursion limit entered a generator expression for the first time.
    pytester.makepyfile(test_rec=RECURSING_TEST)
    for name in ("COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"):
        monkeypatch.delenv(name, raising=False)  # the child runs its own coverage, never the suite's
    monkeypatch.setenv("COVERAGE_CORE", "sysmon")
    output = None
    try:
        result = pytester.run(
            sys.executable,
            "-m",
            "coverage",
            "run",
            f"--data-file={pytester.path / '.coverage'}",
            f"--source={pytester.path}",
            "-m",
            "pytest",
            "--sharpit",
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            timeout=30,
        )
        output = result.stdout.str()
    except pytester.TimeoutExpired:
        pass
    assert output is not None, "the recursing test did not finish within 30 s with --sharpit and a sysmon tracer"
    assert "DID NOT RAISE" not in output
    assert "1 passed" in output or "sharpit.n-plus-one" in output
