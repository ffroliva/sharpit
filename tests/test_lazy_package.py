"""``import sharpit`` stays cheap: the public names load on first use (ci-speed spec §4.2).

Each import case runs in a fresh interpreter, so what it counts is what ``import sharpit`` itself loads; the pytest
process running this file has imported everything already.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BLOCK_FASTAPI = """
    import sys

    class _NoFastAPI:  # a missing [fastapi] extra: the import fails as an absent package
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in ("fastapi", "pydantic"):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None

    sys.meta_path.insert(0, _NoFastAPI())
"""
# captured on the base (b310de30), where ``import sharpit`` imported the adapter eagerly
STARLETTE_MAPPINGS = {
    "basePath": "",
    "mappings": [
        {
            "consumes": None,
            "handler": "__main__:owners",
            "method": "GET",
            "pattern": "/owners/{owner}",
            "produces": None,
        }
    ],
    "page": {"hasMore": False, "limit": 1, "matched": 1, "offset": 0, "returned": 1, "total": 1},
    "total": 1,
}


def _python(script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=os.environ | env,
        check=False,
    )


def _last_json(done: subprocess.CompletedProcess[str]) -> object:
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_import_sharpit_does_not_import_fastapi_or_the_adapter() -> None:
    loaded = _last_json(
        _python(
            """
            import json, sys
            import sharpit
            print(json.dumps({name: name in sys.modules for name in ("fastapi", "pydantic", "sharpit.fastapi")}))
            """
        )
    )

    assert loaded["fastapi"] is False  # pyright: ignore[reportIndexIssue]
    assert loaded["pydantic"] is False  # pyright: ignore[reportIndexIssue]
    assert loaded["sharpit.fastapi"] is False  # pyright: ignore[reportIndexIssue]


def test_the_public_names_resolve_lazily_and_dir_lists_them() -> None:
    facts = _last_json(
        _python(
            """
            import json
            import sharpit
            from sharpit.engine.capture.securitylogs import record_security_event
            from sharpit.fastapi.adapter import install
            from sharpit.fastapi.sources import attach_sql_sources, detach_sql_sources

            star = {}
            exec("from sharpit import *", star)
            try:
                sharpit.typo
            except AttributeError as error:
                missing = str(error)
            print(json.dumps({
                "all": sharpit.__all__,
                "dir": sorted(set(sharpit.__all__) - set(dir(sharpit))),
                "star": sorted(set(sharpit.__all__) - set(star)),
                "same": [
                    sharpit.install is install,
                    sharpit.attach_sql_sources is attach_sql_sources,
                    sharpit.detach_sql_sources is detach_sql_sources,
                    sharpit.record_security_event is record_security_event,
                ],
                "missing": missing,
            }))
            """
        )
    )

    assert facts["all"] == [  # pyright: ignore[reportIndexIssue]
        "__version__",
        "attach_sql_sources",
        "detach_sql_sources",
        "install",
        "record_security_event",
    ]
    assert facts["dir"] == []  # pyright: ignore[reportIndexIssue]
    assert facts["star"] == []  # pyright: ignore[reportIndexIssue]
    assert facts["same"] == [True, True, True, True]  # pyright: ignore[reportIndexIssue]
    assert facts["missing"] == "module 'sharpit' has no attribute 'typo'"  # pyright: ignore[reportIndexIssue]


def test_without_fastapi_a_starlette_install_introspects_as_before(tmp_path: Path) -> None:
    report = _last_json(
        _python(
            textwrap.dedent(BLOCK_FASTAPI)
            + textwrap.dedent(
                """
                import json
                import sharpit
                from starlette.applications import Starlette
                from starlette.responses import PlainTextResponse
                from starlette.routing import Route
                from starlette.testclient import TestClient

                async def owners(_):
                    return PlainTextResponse("ok")

                app = Starlette(routes=[Route("/owners/{owner}", owners)])
                sharpit.install(app, enabled="ON", show_banner=False)
                client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
                print(json.dumps(client.get("/sharpit/api/mappings/flat").json()))
                """
            ),
            SHARPIT_STATE_DIR=str(tmp_path / "state"),
        )
    )

    assert report == STARLETTE_MAPPINGS


def _pyright(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pyright", *args], cwd=ROOT, capture_output=True, text=True, timeout=120, check=False
    )


def test_pyright_rejects_an_unknown_sharpit_name(tmp_path: Path) -> None:
    pytest.importorskip("pyright", reason="pyright is a dev-group tool; the lowest-direct leg syncs --no-dev")
    probe = tmp_path / "probe.py"
    probe.write_text("from sharpit import install, typo\n\nreveal_type(install)\nprint(typo)\n", encoding="utf-8")

    done = _pyright("--outputjson", "--pythonpath", sys.executable, str(probe))
    printed = done.stdout.strip()
    stderr_tail = done.stderr.strip()[-2000:]
    if not printed.startswith("{"):
        version = _pyright("--version")
        if version.returncode or "pyright" not in version.stdout:  # the pip wrapper could not fetch or start its Node
            pytest.skip(f"pyright cannot run here (rc {version.returncode}): {version.stderr.strip()[-500:]}")
    assert printed.startswith("{"), f"pyright printed no JSON (rc {done.returncode}); stderr: {stderr_tail}"
    diagnostics = json.loads(printed)["generalDiagnostics"]
    rules = [(d.get("rule"), d["message"]) for d in diagnostics]

    assert ("reportAttributeAccessIssue", '"typo" is unknown import symbol') in rules
    assert any("-> SharpitHandle" in message for _, message in rules), rules


def test_loading_the_pytest_plugin_does_not_import_fastapi() -> None:
    loaded = _last_json(
        _python(
            """
            import json, sys
            import sharpit.pytest_plugin
            print(json.dumps("fastapi" in sys.modules))
            """
        )
    )

    assert loaded is False


@pytest.mark.parametrize("name", ["install", "attach_sql_sources", "detach_sql_sources", "record_security_event"])
def test_each_public_name_loads_when_it_is_the_first_use(name: str) -> None:
    # found in the blast radius: the eager package import had hidden a dispatch <-> sqla import cycle
    done = _python(f"import sharpit\nsharpit.{name}\n")

    assert done.returncode == 0, done.stderr[-2000:]


def test_the_sqlite_source_imports_first_for_an_early_attach() -> None:
    # the sitecustomize pattern of test_early_attach_failure_does_not_interrupt_session
    done = _python("from sharpit.engine.sources import sqlite\n")

    assert done.returncode == 0, done.stderr[-2000:]


SRC = ROOT / "src"
MODULES = sorted(
    ".".join(path.relative_to(SRC).with_suffix("").parts).removesuffix(".__init__")
    for path in (SRC / "sharpit").rglob("*.py")
)


FIRST_IMPORTS = """
    import collections, dataclasses, functools, importlib, importlib.machinery, importlib.util, json, sys, traceback

    # a module's bytecode is read once and run at each import: reading it again was half of the time
    reads = collections.Counter()
    read = importlib.machinery.SourceFileLoader.get_code

    @functools.cache
    def code(path, name):
        reads[name] += 1
        return read(importlib.machinery.SourceFileLoader(name, path), name)

    importlib.machinery.SourceFileLoader.get_code = lambda loader, name: code(loader.path, name)
    # module spec lookup on sharpit.* is pure on a fixed sys.path; rebuild a fresh ModuleSpec each time so
    # _initializing state never leaks across imports
    orig_find_spec = importlib.machinery.PathFinder.find_spec
    spec_cache = {}

    @classmethod
    def cached_find_spec(cls, fullname, path=None, target=None):
        if fullname.partition(".")[0] != "sharpit":
            return orig_find_spec(fullname, path, target)
        if fullname not in spec_cache:
            spec = orig_find_spec(fullname, path, target)
            if spec is None:
                spec_cache[fullname] = None
            else:
                locs = list(spec.submodule_search_locations) if spec.submodule_search_locations is not None else None
                spec_cache[fullname] = (spec.name, spec.loader, spec.origin, locs)
        hit = spec_cache[fullname]
        if hit is None:
            return None
        name, loader, origin, locs = hit
        spec = importlib.machinery.ModuleSpec(name, loader, origin=origin, is_package=locs is not None)
        if locs is not None:
            spec.submodule_search_locations = list(locs)
        spec.has_location = True
        return spec

    importlib.machinery.PathFinder.find_spec = cached_find_spec
    # so is the text of the methods that dataclasses writes for a class: compiling it was a third of the rest
    compiled = functools.cache(lambda text: compile(text, "<string>", "exec"))
    dataclasses.exec = lambda text, *namespaces: exec(compiled(text), *namespaces)

    def run_batch(modules):
        failed = {}
        before_hits = compiled.cache_info().hits
        for module in modules:
            for name in [name for name in sys.modules if name.partition(".")[0] == "sharpit"]:
                del sys.modules[name]
            try:
                importlib.import_module(module)
            except BaseException as exc:
                missing = (exc.name or "").partition(".")[0] if isinstance(exc, ModuleNotFoundError) else ""
                if not missing or importlib.util.find_spec(missing) is not None:  # else: an optional package is absent
                    failed[module] = traceback.format_exc()[-1500:]
        reused = compiled.cache_info().hits > before_hits
        return {"failed": failed, "most_reads": max(reads.values(), default=0), "methods_reused": reused}

    if sys.argv[1] == "--serve":
        for line in sys.stdin:
            sys.stdout.write(json.dumps(run_batch(json.loads(line))) + "\\n")
            sys.stdout.flush()
    else:
        print(json.dumps(run_batch(json.loads(sys.argv[1]))))
"""
CHUNKS = 8


@pytest.fixture(scope="module")
def _first_imports_worker() -> Iterator[Callable[[list[str]], object]]:
    """One persistent worker per pytest worker process so third-party imports, bytecode and specs load once."""
    proc = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(FIRST_IMPORTS), "--serve"],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    def run(modules: list[str]) -> object:
        assert proc.stdin is not None
        assert proc.stdout is not None
        proc.stdin.write(json.dumps(modules) + "\n")
        proc.stdin.flush()
        reply = proc.stdout.readline()
        if not reply:
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            raise AssertionError(f"first-imports worker exited early (rc={proc.poll()}): {stderr[-2000:]}")
        return json.loads(reply)

    try:
        yield run
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.parametrize("chunk", range(CHUNKS))
def test_every_module_imports_as_the_first_sharpit_import(
    chunk: int, _first_imports_worker: Callable[[list[str]], object]
) -> None:
    # base had none failing: the eager package import loaded the adapter first and hid the cycles. Each import starts
    # without a sharpit module; a process of its own for each of them cost three minutes on Windows.
    modules = MODULES[chunk::CHUNKS]

    assert len(modules) > 1
    found = _first_imports_worker(modules)
    assert found == {"failed": {}, "most_reads": 1, "methods_reused": True}


def test_a_cycle_that_only_a_first_import_shows_is_found(tmp_path: Path) -> None:
    package = tmp_path / "sharpit"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "one.py").write_text("from sharpit.two import B\nA = 1\n")
    (package / "two.py").write_text("B = 2\nfrom sharpit.one import A\n")  # imported first, it hides the cycle

    found = _last_json(_python(FIRST_IMPORTS, json.dumps(["sharpit.two", "sharpit.one"]), PYTHONPATH=str(tmp_path)))

    assert isinstance(found, dict)
    assert list(found["failed"]) == ["sharpit.one"]


def test_first_imports_and_pyright_do_not_spawn_redundant_subprocesses(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost pin (TS-003): reuse one persistent worker across first-import chunks and invoke pyright once."""
    spawns = 0
    orig_popen = subprocess.Popen

    def count_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        nonlocal spawns
        spawns += 1
        return orig_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", count_popen)
    monkeypatch.setattr(sys.modules[__name__], "MODULES", ["sharpit.settings"] * (CHUNKS * 2))

    params = list(inspect.signature(test_every_module_imports_as_the_first_sharpit_import).parameters)
    extra = [request.getfixturevalue(name) for name in params[1:]]
    test_every_module_imports_as_the_first_sharpit_import(0, *extra)
    test_every_module_imports_as_the_first_sharpit_import(1, *extra)
    chunk_spawns = spawns

    pyright_calls = 0

    def fake_pyright(*args: str) -> subprocess.CompletedProcess[str]:
        nonlocal pyright_calls
        pyright_calls += 1
        if "--version" in args:
            return subprocess.CompletedProcess(["pyright", *args], 0, "pyright 1.1.380\n", "")
        payload = {
            "generalDiagnostics": [
                {"rule": "reportAttributeAccessIssue", "message": '"typo" is unknown import symbol'},
                {"rule": None, "message": 'Type of "install" is "(...) -> SharpitHandle"'},
            ]
        }
        return subprocess.CompletedProcess(["pyright", *args], 1, json.dumps(payload), "")

    monkeypatch.setattr(sys.modules[__name__], "_pyright", fake_pyright)
    test_pyright_rejects_an_unknown_sharpit_name(tmp_path)

    assert chunk_spawns <= 1
    assert pyright_calls == 1
