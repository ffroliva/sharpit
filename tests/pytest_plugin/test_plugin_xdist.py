from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules


def test_plugin_loads_without_xdist(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_pass(): assert True")
    plain = pytester.runpytest_inprocess("-p", "no:xdist", "-q")
    enabled = pytester.runpytest_inprocess(
        "-p", "no:xdist", "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "-q"
    )
    assert plain.ret == 0
    assert enabled.ret == 0


def test_conftest_crash_still_restores(pytester: pytest.Pytester) -> None:
    original_connect = sqlite3.connect
    pytester.makeconftest("raise RuntimeError('conftest import failed')")
    pytester.makepyfile("def test_never_runs(): pass")

    pytester.runpytest_inprocess("--sharpit", "-q")

    assert sqlite3.connect is original_connect


def test_xdist_report_written_once_by_controller(pytester: pytest.Pytester) -> None:
    original_connect = sqlite3.connect
    pytester.makepyfile(
        """
        import sqlite3
        def test_left(): sqlite3.connect(':memory:').execute('SELECT 1')
        def test_right(): sqlite3.connect(':memory:').execute('SELECT 2')
        """
    )

    result = pytester.runpytest(
        "-n", "2", "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert len(data["workers"]) == 2
    assert len(data["tests"]) == 2
    assert sqlite3.connect is original_connect


def test_xdist_app_seen_by_one_worker_passes(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        def test_register_app():
            from fastapi import FastAPI
            import sharpit
            app = FastAPI()
            app.get('/ok')(lambda: {'ok': True})
            sharpit.install(app)
        """
    )
    result = pytester.runpytest_inprocess(
        "-n", "2", "--sharpit", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )
    assert result.ret == 0
    assert "no application found" not in result.stdout.str()
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["advisors"][0]["status"] == "PASSED"


def test_xdist_untraced_driver_unknown(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sys, types
        sys.modules['asyncpg'] = types.ModuleType('asyncpg')
        import sqlite3
        def test_sql(): sqlite3.connect(':memory:').execute('SELECT 1')
        """
    )
    result = pytester.runpytest_inprocess(
        "-n", "2", "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )
    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert any("untraced database driver in use: asyncpg" in r for r in data["statusReasons"])


def test_controller_warning_does_not_add_a_master_worker(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makepyfile("import sqlite3\ndef test_sql(): sqlite3.connect(':memory:').execute('SELECT 1')")
    monkeypatch.setenv("SHARPIT_EXPOSE_VALUES", "FULL")
    result = pytester.runpytest_inprocess(
        "-n", "2", "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )
    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert "master" not in {worker["id"] for worker in data["workers"]}


def test_reports_written_and_valid(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_empty(): pass")

    result = pytester.runpytest(
        "--sharpit", "--sharpit-allow-unknown", "--sharpit-report=report.json", "--sharpit-junit=report.xml", "-q"
    )

    assert result.ret == 0
    import jsonschema

    data = json.loads((pytester.path / "report.json").read_text())
    schema_path = Path(__file__).resolve().parents[2] / "src/sharpit/engine/testsession/report.schema.json"
    jsonschema.validate(data, json.loads(schema_path.read_text()))
    assert data["schema"] == "sharpit-report/1"
    assert (pytester.path / "report.xml").exists()
    ET.parse(pytester.path / "report.xml")


def test_xdist_controller_never_imports_app_code(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="import os\nfrom pathlib import Path\n"
        "Path('imports.txt').open('a').write(os.environ.get('PYTEST_XDIST_WORKER', 'controller') + '\\n')\n"
        "from fastapi import FastAPI\napp=FastAPI()\n@app.get('/x')\ndef x(): return 1"
    )
    pytester.makepyfile("def test_a(): pass\ndef test_b(): pass")

    result = pytester.runpytest_inprocess(
        "-n",
        "2",
        "--sharpit",
        "--sharpit-app=appmod:app",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
    )

    assert result.ret == 0
    imports = (pytester.path / "imports.txt").read_text().splitlines()
    assert "controller" not in imports


def test_xdist_crashed_worker_unknown(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("import os\ndef test_a(): pass\ndef test_crash(): os._exit(1)")

    result = pytester.runpytest_inprocess(
        "-n", "2", "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret != 3
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert any(worker["status"] == "missing" for worker in data["workers"])


def test_xdist_each_worker_restores(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        """
        import pathlib
        import sqlite3
        import pytest
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            worker = getattr(config, 'workerinput', {}).get('workerid')
            if worker:
                pathlib.Path(f'restored-{worker}.txt').write_text(str(sqlite3.connect is sqlite3.dbapi2.connect))
        """
    )
    pytester.makepyfile(
        "import sqlite3\ndef test_a(): sqlite3.connect(':memory:')\ndef test_b(): sqlite3.connect(':memory:')"
    )

    result = pytester.runpytest_inprocess(
        "-n",
        "2",
        "--dist=each",
        "--sharpit",
        "--sharpit-no-advisors",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
    )

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert {worker["status"] for worker in data["workers"]} == {"ok"}
    assert {test["worker"] for test in data["tests"]} == {"gw0", "gw1"}
    assert (pytester.path / "restored-gw0.txt").read_text() == "True"
    assert (pytester.path / "restored-gw1.txt").read_text() == "True"


def test_xdist_tx_without_n_merges(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("import sqlite3\ndef test_a(): sqlite3.connect(':memory:').execute('SELECT 1')")
    result = pytester.runpytest_inprocess(
        "--tx=popen",
        "--sharpit",
        "--sharpit-no-advisors",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
    )
    if "--tx" in result.stderr.str() or "unrecognized arguments" in result.stderr.str():
        pytest.skip("pytest-xdist does not provide --tx popen on this platform")

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["totals"]["queries"] == 1


_INSTALL_ON_GW0 = """
import importlib
import os

def test_worker_specific_app():
    if os.environ.get('PYTEST_XDIST_WORKER', 'gw0') == 'gw0':
        from fastapi import FastAPI
        import sharpit
        app = FastAPI()
        app.get('/ok')(lambda: {'ok': True})
        sharpit.install(app)
    else:
        assert importlib.import_module('otherapp').app is not None
"""


def test_xdist_snapshot_suppresses_worker_autodetect(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        otherapp="""
        from fastapi import FastAPI
        app = FastAPI()
        @app.get('/other')
        def other():
            return []
        """,
        test_mixed=_INSTALL_ON_GW0,
    )

    result = pytester.runpytest_inprocess(
        "-n", "2", "--dist=each", "--sharpit", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    data = json.loads((pytester.path / "report.json").read_text())
    apps = [app["app"] for app in data["advisors"][0]["apps"]]
    assert "otherapp:app" not in apps
    assert len(apps) == 1
    assert "sharpit: using app" not in result.stdout.str()


def test_a_failed_sink_hook_in_a_worker_makes_the_run_unknown(pytester: pytest.Pytester) -> None:
    """A worker's SQL hook and the controller's final snapshot fail: each is named, so the run is `unknown`."""
    pytester.makeconftest(
        """
        import pytest
        from sharpit.engine.testsession import sink
        _filtered_rule = sink.filtered_rule
        _snapshot_apps = sink.TestSessionSink.snapshot_apps
        def broken(*args, **kwargs): raise RuntimeError('injected')
        sink.filtered_rule = broken
        def pytest_configure(config):
            if not hasattr(config, "workerinput"):  # the controller only: its report keeps every worker part
                sink.TestSessionSink.snapshot_apps = broken
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            sink.filtered_rule = _filtered_rule
            sink.TestSessionSink.snapshot_apps = _snapshot_apps
        """
    )
    pytester.makepyfile(
        """
        import sqlite3

        def test_n_plus_one():
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE TABLE pets (id INTEGER)")
            for _ in range(10):
                conn.execute("SELECT id FROM pets WHERE id = 1").fetchall()
        """
    )

    with pytest.MonkeyPatch.context() as patch:
        without_driver_modules(patch)
        result = pytester.runpytest_inprocess(
            "-n", "1", "--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q"
        )

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["unknownReasons"] == [
        "source 'pytest-plugin' not attached in worker gw0",
        "source 'pytest-plugin' not attached in worker controller",
    ]
    assert result.ret == 1


def test_xdist_controllers_stay_in_process(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cost pin (TS-003): xdist tests run the pytest controller in process while workers remain real subprocesses."""
    import ast

    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    sites = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "runpytest_subprocess"
    ]
    assert len(sites) == 0, f"test_plugin_xdist.py has {len(sites)} runpytest_subprocess call sites (expected 0)"

    subprocesses = 0
    real_subprocess = pytester.runpytest_subprocess

    def counted(*args: object, **kwargs: object) -> object:
        nonlocal subprocesses
        subprocesses += 1
        return real_subprocess(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pytester, "runpytest_subprocess", counted)
    test_plugin_loads_without_xdist(pytester)
    test_xdist_controller_never_imports_app_code(pytester)
    assert subprocesses == 0, f"xdist checks spawned {subprocesses} controller subprocesses"
