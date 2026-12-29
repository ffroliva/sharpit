"""The repo conftest's checks, end to end: the SQLAlchemy mark still bites and parses only collected modules, a module
that leaves ``sqlite3.connect`` replaced or keeps a name for it fails its own collection, not the tests of a later file,
and a test that leaves a sensor on fails itself."""

import os
import sqlite3
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest

from conftest import get_paths

TESTS = Path(__file__).parent
PLANTED_LINE = "test_planted.py imports sqlalchemy at module level without pytestmark = pytest.mark.needs_sqlalchemy"
COUNTER = """
from pathlib import Path

import conftest

_check = conftest.sqlalchemy_imports_without_marker
_calls = []


def _counting(source):
    _calls.append(source)
    return _check(source)


conftest.sqlalchemy_imports_without_marker = _counting


def pytest_unconfigure(config):
    Path("count.txt").write_text(str(len(_calls)))
"""


@pytest.fixture
def nested(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """A nested run with the repo conftest as a plugin and no CI partition leaking in."""
    paths = [str(TESTS), str(pytester.path), os.environ.get("PYTHONPATH", "")]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(p for p in paths if p))
    monkeypatch.delenv("SHARPIT_SHARD", raising=False)
    monkeypatch.delenv("SHARPIT_GATES_SHARD", raising=False)
    return pytester


# needs_sqlalchemy: without SQLAlchemy, pytest_ignore_collect skips marked modules and never reaches this check
@pytest.mark.needs_sqlalchemy
def test_an_unmarked_sqlalchemy_module_still_fails_collection_with_the_same_text(nested: pytest.Pytester) -> None:
    nested.makepyfile(test_planted="import sqlalchemy\n\n\ndef test_a():\n    assert sqlalchemy\n")
    result = nested.runpytest_subprocess("-p", "conftest", "--collect-only", "-q", "-p", "no:cacheprovider")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert PLANTED_LINE in result.outlines


def test_a_single_node_id_run_parses_only_its_own_module(nested: pytest.Pytester) -> None:
    nested.makepyfile(**{f"test_m{i:02d}": "def test_a():\n    pass\n" for i in range(30)})
    nested.makepyfile(counter=COUNTER)
    result = nested.runpytest_subprocess(
        "-p", "conftest", "-p", "counter", "--collect-only", "-q", "-p", "no:cacheprovider", "test_m07.py::test_a"
    )
    assert result.ret == pytest.ExitCode.OK
    assert int((nested.path / "count.txt").read_text()) == 1


PATCHES_AT_IMPORT = """
import sqlite3

real = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: real(*args, **kwargs)


def test_a():
    pass
"""
INSTALLS_AT_IMPORT = """
from fastapi import FastAPI

from sharpit import install

install(FastAPI(), enabled="ON", show_banner=False)


def test_a():
    pass
"""
READS_CONNECT_AT_IMPORT = """
import sqlite3

KIND = type(sqlite3.connect).__name__


def test_the_file_collected_next_sees_the_real_connect():
    assert KIND == "builtin_function_or_method"
"""
KEEPS_CONNECT_AT_IMPORT = """
from sqlite3 import connect


def test_a():
    assert connect
"""


@pytest.mark.parametrize("planted", [PATCHES_AT_IMPORT, INSTALLS_AT_IMPORT], ids=["patch", "install"])
def test_a_module_that_leaves_sqlite3_patched_fails_its_own_collection(nested: pytest.Pytester, planted: str) -> None:
    nested.makepyfile(test_a_planted=planted, test_b_reader=READS_CONNECT_AT_IMPORT)
    result = nested.runpytest_subprocess(
        "-p", "conftest", "-q", "-p", "no:cacheprovider", "--continue-on-collection-errors"
    )
    assert "test_a_planted.py left sqlite3.connect patched when it was collected" in result.stdout.str()
    assert result.parseoutcomes() == {"passed": 1, "errors": 1}


def test_a_module_that_patches_sqlite3_and_then_fails_to_import_does_not_fail_the_next_file(
    nested: pytest.Pytester,
) -> None:
    raises = PATCHES_AT_IMPORT.replace("def test_a", 'raise RuntimeError("planted import failure")\n\n\ndef test_a')
    nested.makepyfile(test_a_planted=raises, test_b_reader=READS_CONNECT_AT_IMPORT)
    result = nested.runpytest_subprocess(
        "-p", "conftest", "-q", "-p", "no:cacheprovider", "--continue-on-collection-errors"
    )
    assert result.parseoutcomes() == {"passed": 1, "errors": 1}
    assert "RuntimeError: planted import failure" in result.stdout.str()
    assert "left sqlite3.connect patched" not in result.stdout.str()


def test_a_module_that_keeps_a_name_for_sqlite3_connect_fails_its_own_collection(nested: pytest.Pytester) -> None:
    nested.makepyfile(test_a_planted=KEEPS_CONNECT_AT_IMPORT, test_b_reader=READS_CONNECT_AT_IMPORT)
    result = nested.runpytest_subprocess(
        "-p", "conftest", "-q", "-p", "no:cacheprovider", "--continue-on-collection-errors"
    )
    assert "test_a_planted.py binds connect to sqlite3.connect" in result.stdout.str()
    assert result.parseoutcomes() == {"passed": 1, "errors": 1}


def test_reading_the_sample_apps_paths_leaves_sqlite3_unpatched() -> None:
    before = sqlite3.connect
    assert "/sharpit/api/overview" in get_paths()
    assert sqlite3.connect is before


LEAVES_A_SENSOR_ON = """
from fastapi import FastAPI

from sharpit import install
from sharpit.engine.sensors import audit

kept = []


def test_a(monkeypatch):
    monkeypatch.setattr(audit.hub, "_add_hook", lambda hook: None)
    monkeypatch.setattr(audit.hub, "_installed", False)
    kept.append(install(FastAPI(), enabled="ON", show_banner=False, agent_sensors=(SENSOR,),
                        agent_security_sinks_request_values=True))


def test_b():
    pass
"""


SENSORS = {"watch": "security-sinks", "audit": "processes"}


@pytest.fixture(scope="module")
def left_on(tmp_path_factory: pytest.TempPathFactory) -> list[str]:
    """The summary of one nested run with a module for each sensor."""
    folder = tmp_path_factory.mktemp("left_on")
    for name, sensor in SENSORS.items():
        (folder / f"test_{name}.py").write_text(LEAVES_A_SENSOR_ON.replace("SENSOR", repr(sensor)), encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if name not in ("SHARPIT_SHARD", "SHARPIT_GATES_SHARD")}
    paths = os.pathsep.join(path for path in (str(TESTS), str(folder), env.get("PYTHONPATH", "")) if path)
    command = [sys.executable, "-m", "pytest", "-p", "conftest", "-q", "-rA", "-p", "no:cacheprovider"]
    done = subprocess.run(
        command, cwd=folder, env={**env, "PYTHONPATH": paths, "COLUMNS": "400"}, capture_output=True, text=True
    )
    return done.stdout.splitlines()


@pytest.mark.parametrize(
    ("module", "left"),
    [("watch", "SecuritySinksSensor, TemplateSink"), ("audit", "ProcessesSensor")],
    ids=["watch", "audit"],
)
def test_a_test_that_leaves_a_sensor_on_fails_by_name_and_the_next_one_passes(
    left_on: list[str], module: str, left: str
) -> None:
    mine = [line for line in left_on if f" test_{module}.py::" in line]
    assert [line.split(" - ")[0] for line in mine] == [
        f"PASSED test_{module}.py::test_a",
        f"PASSED test_{module}.py::test_b",
        f"ERROR test_{module}.py::test_a",
    ]
    assert fnmatch(mine[-1], f"*test left on *{left} (call *")
