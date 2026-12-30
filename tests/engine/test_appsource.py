"""engine/appsource.py: the bounded app-source index and the one package-root resolver (spec §4.2)."""

from __future__ import annotations

import ast
import builtins
import functools
import gc
import importlib
import itertools
import os
import stat
import sys
import types
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from fastapi import APIRouter, FastAPI
from sharpit.engine import appsource, tools
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.architecture.report import architecture_service
from sharpit.engine.collectors.config import config_report
from sharpit.engine.collectors.fastapi_advisor import report as fastapi_report
from sharpit.engine.collectors.pentesting.evidence import SyntheticResponse
from sharpit.engine.collectors.pentesting.service import PentestingService
from sharpit.engine.context import SharpitContext
from sharpit.engine.endpoints import Endpoint, endpoint_targets
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.tools04.fastapi import fastapi_service
from sharpit.engine.tools04.security import security_service
from sharpit.fastapi.install import install
from sharpit.fastapi.introspector import FastApiIntrospector
from sharpit.settings import SharpitSettings

SRC = Path(__file__).resolve().parents[2] / "src" / "sharpit"
CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "getenv_corpus"
ACTIVATION = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _module(name: str, file: Path | None = None, package: Path | None = None, **values: object) -> types.ModuleType:
    module = types.ModuleType(name)
    if file is not None:
        module.__file__ = str(file)
    if package is not None:
        module.__path__ = [str(package)]
    vars(module).update(values)
    return module


def _ctx(scan: tuple[str, ...] | bool, caller: str | None = None) -> SharpitContext:
    settings = SharpitSettings(config_scan=scan)
    return SharpitContext(settings, ACTIVATION, None, caller_module=caller)  # pyright: ignore[reportArgumentType]


def test_appsource_never_imports_or_follows_symlinks(tmp_path: Path) -> None:
    pkg = tmp_path / "trap_pkg_appsource"
    _write(pkg / "__init__.py")
    _write(pkg / "mod.py", "import builtins\nbuiltins._appsource_imported = True\ndef handler():\n    pass\n")
    outside = tmp_path / "outside"
    _write(outside / "o.py", "def leaked():\n    pass\n")
    linked: list[str] = []
    if sys.platform == "win32":
        import _winapi  # noqa: PLC0415 - Windows only

        _winapi.CreateJunction(str(outside), str(pkg / "jlink"))
        linked.append("trap_pkg_appsource.jlink.o")
    try:
        (pkg / "slink.py").symlink_to(outside / "o.py")
        (pkg / "sdir").symlink_to(outside, target_is_directory=True)
        linked += ["trap_pkg_appsource.slink", "trap_pkg_appsource.sdir.o"]
    except OSError:  # symlinks need developer mode on Windows; the junction still covers containment
        pass

    index = appsource.build_index(pkg)

    assert "trap_pkg_appsource.mod" in index.modules
    assert index.modules["trap_pkg_appsource.mod"].functions == ("handler",)
    assert "trap_pkg_appsource.mod" not in sys.modules
    assert not hasattr(builtins, "_appsource_imported")
    assert linked
    for name in linked:
        assert name not in index.modules, name
    assert not any(m.path.is_relative_to(outside) for m in index.modules.values())


def test_bounded_files_and_size(tmp_path: Path) -> None:
    pkg = tmp_path / "bounded"
    for n in range(4):
        _write(pkg / f"m{n}.py", f"X{n} = {n}\n")
    _write(pkg / "zz_big.py", "#" * 2048 + "\n")

    capped = appsource.build_index(pkg, max_files=2)
    sized = appsource.build_index(pkg, max_file_bytes=1024)

    assert len(capped.modules) == 2
    assert capped.truncated is True
    assert sorted(sized.modules) == ["bounded.m0", "bounded.m1", "bounded.m2", "bounded.m3"]
    assert sized.truncated is False
    assert any("zz_big.py" in reason for reason in sized.limitations)


def test_fifo_and_device_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "special"
    _write(pkg / "ok.py", "A = 1\n")
    fifo = _write(pkg / "fifo.py", "B = 2\n")
    real_stat = os.stat

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real_stat(path, *args, **kwargs)
        if os.path.basename(os.fsdecode(path)) == fifo.name:  # pyright: ignore[reportUnknownArgumentType]
            values = list(result)
            values[stat.ST_MODE] = stat.S_IFIFO | 0o644
            return os.stat_result(values)
        return result

    monkeypatch.setattr(appsource.os, "stat", fake_stat)
    index = appsource.build_index(pkg, thread=False)

    assert "special.ok" in index.modules
    assert "special.fifo" not in index.modules
    assert any("fifo.py" in reason for reason in index.limitations)


def test_recursion_error_is_a_limitation(tmp_path: Path) -> None:
    pkg = tmp_path / "deep"
    _write(pkg / "fine.py", "import os\nfrom .sibling import x\n")
    _write(pkg / "nested.py", "x = " + "(" * 200_000 + ")" * 200_000 + "\n")
    _write(pkg / "broken.py", "def (:\n")

    index = appsource.build_index(pkg)

    assert "deep.fine" in index.modules
    assert index.modules["deep.fine"].imports == ("os", "deep.sibling")
    assert "deep.nested" not in index.modules
    assert any("nested.py" in reason for reason in index.limitations)
    assert any("broken.py" in reason for reason in index.limitations)


def test_resolve_package_root_from_factory_app(tmp_path: Path) -> None:
    pkg = _write(tmp_path / "factory_app" / "__init__.py").parent
    app = types.SimpleNamespace()  # type(app).__module__ is "types": the resolver must find the holder module
    modules: dict[str, object] = {
        "factory_app": _module("factory_app", pkg / "__init__.py", pkg),
        "factory_app.main": _module("factory_app.main", pkg / "main.py", app=app),
        "types": types,
    }

    assert appsource.resolve_package_root(app, modules) == pkg


def test_single_module_app_indexes_only_that_file(tmp_path: Path) -> None:
    solo = _write(tmp_path / "solo_app.py", "import os\nAPP = object()\ndef create():\n    pass\n")
    _write(tmp_path / "neighbour.py", "def other():\n    pass\n")
    app = object()

    root = appsource.resolve_package_root(app, {"solo_app": _module("solo_app", solo, app=app)})
    assert root == solo
    index = appsource.build_index(solo)

    assert sorted(index.modules) == ["solo_app"]
    assert index.modules["solo_app"].functions == ("create",)


def test_main_module_app_not_scanned_with_reason(tmp_path: Path) -> None:
    app = object()
    reasons: list[str] = []

    root = appsource.resolve_package_root(
        app, {"__main__": _module("__main__", _write(tmp_path / "run.py"), app=app)}, reasons=reasons
    )

    assert root is None
    assert len(reasons) == 1
    assert "__main__" in reasons[0]


def test_app_package_setting_never_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _write(tmp_path / "loaded_pkg_appsource" / "__init__.py").parent
    _write(tmp_path / "lazy_parent_appsource" / "__init__.py", "import builtins\nbuiltins._appsource_parent = True\n")
    _write(tmp_path / "lazy_parent_appsource" / "child.py")
    monkeypatch.syspath_prepend(str(tmp_path))
    modules: dict[str, object] = {
        "loaded_pkg_appsource": _module("loaded_pkg_appsource", loaded / "__init__.py", loaded)
    }
    reasons: list[str] = []

    found = appsource.resolve_package_root(None, modules, app_package="loaded_pkg_appsource")
    missing = appsource.resolve_package_root(
        None, sys.modules, app_package="lazy_parent_appsource.child", reasons=reasons
    )

    assert found == loaded
    assert missing is None
    assert "lazy_parent_appsource" not in sys.modules
    assert not hasattr(builtins, "_appsource_parent")
    assert any("lazy_parent_appsource" in reason for reason in reasons)


def _resolver_names(tree: ast.AST, label: str) -> list[str]:
    # A meta-path finder's own find_spec method delegating to the finders behind it is import-system plumbing, not
    # package-root resolution: exempt only a `.find_spec(...)` call inside a class's method named find_spec.
    exempt = {
        id(call.func)
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef)
        for method in cls.body
        if isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef) and method.name == "find_spec"
        for call in ast.walk(method)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "find_spec"
    }
    found: list[str] = []
    for node in ast.walk(tree):
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
        if name in ("find_spec", "submodule_search_locations") and id(node) not in exempt:
            found.append(f"{label}:{node.lineno} {name}")  # type: ignore[attr-defined]
    return found


def _root_resolvers_outside_appsource() -> list[str]:
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "appsource.py" and path.parent.name == "engine":
            continue
        found += _resolver_names(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(SRC).as_posix())
    return found


_FINDER_SRC = """
class F:
    def find_spec(self, name, path=None, target=None):
        return next(g.find_spec(name) for g in [])
"""


def test_guard_exempts_a_finder_delegating_inside_its_find_spec() -> None:
    assert _resolver_names(ast.parse(_FINDER_SRC), "f.py") == []


@pytest.mark.parametrize(
    "source",
    [
        "importlib.util.find_spec('x')",
        "class F:\n def other(self): return importlib.util.find_spec('x')",
        "def find_spec(name): return importlib.util.find_spec(name)",
        "class F:\n def find_spec(self): return m.submodule_search_locations",
    ],
)
def test_guard_still_flags_a_resolver_outside_a_finder_method(source: str) -> None:
    assert len(_resolver_names(ast.parse(source), "f.py")) == 1


def test_config_uses_the_one_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "cfg_app_appsource"
    _write(pkg / "__init__.py")
    _write(pkg / "conf.py", 'import os\nX = os.getenv("ONE_RESOLVER_KEY")\n')
    calls: list[str | None] = []

    def spy(app: object, modules: object, **kwargs: Any) -> Path | None:
        calls.append(kwargs.get("app_package"))
        return pkg

    monkeypatch.setattr(appsource, "resolve_package_root", spy)
    report = config_report(_ctx(True, caller="cfg_app_appsource.main"), None, None, False, None, None, environ={})

    assert calls == ["cfg_app_appsource.main"]
    assert "ONE_RESOLVER_KEY" in [s["name"] for s in report["propertySuggestions"]]
    assert _root_resolvers_outside_appsource() == []


def test_source_index_not_retained_after_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(CORPUS))
    real = appsource.build_index
    refs: list[weakref.ref[appsource.SourceIndex]] = []

    def recording(root: Path, **kwargs: Any) -> appsource.SourceIndex:
        index = real(root, **kwargs)
        refs.append(weakref.ref(index))
        return index

    monkeypatch.setattr(appsource, "build_index", recording)
    ctx = _ctx(("pkg",))
    report = config_report(ctx, None, None, False, None, None, environ={})
    gc.collect()

    assert "FORM_A" in [s["name"] for s in report["propertySuggestions"]]
    assert len(refs) == 1
    assert refs[0]() is None


# ---- fix round 1 (council-claude #1-#3, review-gemini #1) ---------------------------------------------------------


def test_main_reexport_resolves_the_real_package(tmp_path: Path) -> None:
    # `python run.py` with `from myapp.main import app`: __main__ re-exports the app, myapp.main defines it
    pkg = _write(tmp_path / "myapp" / "__init__.py").parent
    app = object()
    modules: dict[str, object] = {
        "myapp": _module("myapp", pkg / "__init__.py", pkg),
        "myapp.main": _module("myapp.main", pkg / "main.py", app=app),
        "__main__": _module("__main__", _write(tmp_path / "run.py"), app=app),
    }

    assert appsource.resolve_package_root(app, modules) == pkg


def test_python_dash_m_package_resolves(tmp_path: Path) -> None:
    # `python -m myapp`: only __main__ (myapp/__main__.py) holds the app; its __package__ names the package
    pkg = _write(tmp_path / "myapp" / "__init__.py").parent
    app = object()
    main = _module("__main__", _write(pkg / "__main__.py"), app=app, __package__="myapp")
    modules: dict[str, object] = {"myapp": _module("myapp", pkg / "__init__.py", pkg), "__main__": main}

    assert appsource.resolve_package_root(app, modules) == pkg


def test_app_package_beats_autodetect(tmp_path: Path) -> None:
    other = _write(tmp_path / "other_pkg" / "__init__.py").parent
    mine = _write(tmp_path / "mine_pkg" / "__init__.py").parent
    app = object()
    modules: dict[str, object] = {
        "other_pkg": _module("other_pkg", other / "__init__.py", other, app=app),
        "mine_pkg": _module("mine_pkg", mine / "__init__.py", mine),
    }

    assert appsource.resolve_package_root(app, modules, app_package="mine_pkg") == mine


def test_app_package_overrides_a_script_main(tmp_path: Path) -> None:
    # `python run.py` defining the app itself: not scanned by default, but app_package must fix it as the reason says
    pkg = _write(tmp_path / "myapp" / "__init__.py").parent
    app = object()
    modules: dict[str, object] = {
        "myapp": _module("myapp", pkg / "__init__.py", pkg),
        "__main__": _module("__main__", _write(tmp_path / "run.py"), app=app),
    }

    assert appsource.resolve_package_root(app, modules, app_package="myapp") == pkg


def test_wall_budget_checked_per_directory_entry(tmp_path: Path) -> None:
    deep = tmp_path / "deep_dirs"
    for n in range(40):  # wide, not deep (Windows MAX_PATH); no .py file anywhere
        (deep / f"d{n}" / "sub").mkdir(parents=True)

    index = appsource.build_index(deep, wall_budget_s=0.0, thread=False)

    assert index.truncated is True
    assert any("budget" in reason for reason in index.limitations)


def test_unparsable_files_count_toward_max_files(tmp_path: Path) -> None:
    pkg = tmp_path / "broken_many"
    for n in range(6):
        _write(pkg / f"b{n}.py", "def (:\n")

    index = appsource.build_index(pkg, max_files=2, thread=False)

    assert index.truncated is True
    assert len(index.limitations) == 3


def test_file_grown_past_the_size_bound_after_stat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "grown"
    _write(pkg / "small.py", "A = 1\n")
    grown = _write(pkg / "grown.py", "B = 2\n" + "#" * 2048 + "\n")
    real_stat = os.stat

    def zero_size(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real_stat(path, *args, **kwargs)
        if os.path.basename(os.fsdecode(path)) == grown.name:  # pyright: ignore[reportUnknownArgumentType]
            values = list(result)
            values[stat.ST_SIZE] = 0  # a pseudo-file, or one that grew between stat and read
            return os.stat_result(values)
        return result

    monkeypatch.setattr(appsource.os, "stat", zero_size)
    index = appsource.build_index(pkg, max_file_bytes=1024, thread=False)

    assert "grown.small" in index.modules
    assert "grown.grown" not in index.modules
    assert any("grown.py" in reason for reason in index.limitations)


def test_find_pyproject_path_locates_pyproject(tmp_path: Path) -> None:
    project = tmp_path / "my_project"
    pkg = project / "src" / "pkg"
    _write(pkg / "__init__.py")
    pyproject = _write(project / "pyproject.toml", "[project]\nname='pkg'\n")
    assert appsource.find_pyproject_path(pkg, [str(project / "src")]) == pyproject


def test_find_pyproject_path_refuses_site_packages(tmp_path: Path) -> None:
    site_pkg = tmp_path / "site-packages" / "pkg"
    _write(site_pkg / "__init__.py")
    _write(tmp_path / "site-packages" / "pyproject.toml", "[project]\nname='pkg'\n")
    assert appsource.find_pyproject_path(site_pkg, [str(tmp_path / "site-packages")]) is None


def test_find_pyproject_path_refuses_dist_packages(tmp_path: Path) -> None:
    dist_pkg = tmp_path / "dist-packages" / "pkg"
    _write(dist_pkg / "__init__.py")
    _write(tmp_path / "dist-packages" / "pyproject.toml", "[project]\nname='pkg'\n")
    assert appsource.find_pyproject_path(dist_pkg, [str(tmp_path / "dist-packages")]) is None


def test_find_project_root_locates_ancestor_with_build_file(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    nested = project / "a" / "b" / "myapp"
    _write(nested / "__init__.py")
    _write(project / "requirements.txt", "bandit\n")
    assert appsource.find_project_root(nested) == project


def test_find_pyproject_and_root_symlink_loop_returns_none(tmp_path: Path) -> None:
    link_a = tmp_path / "loop_a"
    link_b = tmp_path / "loop_b"
    try:
        link_a.symlink_to(link_b)
        link_b.symlink_to(link_a)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks cannot be created in this environment")
    assert appsource.find_pyproject_path(link_a, [str(tmp_path)]) is None
    assert appsource.find_project_root(link_a) is None


def test_find_project_root_none_returns_none() -> None:
    assert appsource.find_project_root(None) is None


def test_find_project_root_refuses_site_and_dist_packages(tmp_path: Path) -> None:
    site_pkg = tmp_path / "site-packages" / "pkg"
    _write(site_pkg / "__init__.py")
    _write(tmp_path / "site-packages" / "requirements.txt", "bandit\n")
    assert appsource.find_project_root(site_pkg) is None

    dist_pkg = tmp_path / "dist-packages" / "pkg"
    _write(dist_pkg / "__init__.py")
    _write(tmp_path / "dist-packages" / "requirements.txt", "bandit\n")
    assert appsource.find_project_root(dist_pkg) is None


def test_find_project_root_stops_at_home_and_filesystem_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "fakehome"
    app = home / "workspace" / "sub" / "myapp"
    _write(app / "__init__.py")
    _write(home / "pyproject.toml", "[project]\nname='proj'\n")
    monkeypatch.setattr(Path, "home", lambda: home)
    assert appsource.find_project_root(app) is None


def test_find_project_root_handles_home_resolve_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    app = project / "src" / "myapp"
    _write(app / "__init__.py")
    _write(project / "pyproject.toml", "[project]\nname='proj'\n")

    def failing_home() -> Path:
        raise OSError("Simulated home resolve failure")

    monkeypatch.setattr(Path, "home", failing_home)
    assert appsource.find_project_root(app) == project


def test_find_project_root_handles_parent_resolve_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = tmp_path / "a" / "b" / "myapp"
    _write(app / "__init__.py")

    real_resolve = Path.resolve
    call_count = 0

    def failing_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            raise OSError("Simulated parent resolve failure")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    assert appsource.find_project_root(app) is None


def test_find_project_root_and_pyproject_handles_package_root_resolve_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "myapp"
    _write(app / "__init__.py")

    def failing_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        raise OSError("Cannot resolve package root")

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    assert appsource.find_project_root(app) is None
    assert appsource.find_pyproject_path(app, [str(tmp_path)]) is None


def test_appsource_scandir_oserror_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = tmp_path / "myapp"
    _write(app / "__init__.py")

    def failing_scandir(path: Any) -> Any:
        raise OSError("Permission denied")

    monkeypatch.setattr(appsource.os, "scandir", failing_scandir)
    assert not appsource._has_requirements(tmp_path)


def test_appsource_is_file_oserror_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "broken_file.txt"

    def failing_is_file(self: Path) -> bool:
        raise OSError("Stat failed")

    monkeypatch.setattr(Path, "is_file", failing_is_file)
    assert not appsource._is_file(target)


def test_test_modules_excluded_from_index(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "__init__.py")
    _write(pkg / "core.py", "X = 1\n")
    _write(pkg / "attestation.py", "X = 2\n")
    _write(pkg / "contests.py", "X = 3\n")
    _write(pkg / "backtesting" / "engine.py", "X = 4\n")
    _write(pkg / "contest" / "runner.py", "X = 5\n")
    _write(pkg / "tests" / "__init__.py")
    _write(pkg / "tests" / "test_x.py", "print('x')\n")
    _write(pkg / "tests" / "helper.py", "print('h')\n")
    _write(pkg / "test" / "__init__.py")
    _write(pkg / "test" / "unit.py", "print('u')\n")
    _write(pkg / "testing" / "__init__.py")
    _write(pkg / "testing" / "fixtures.py", "print('f')\n")
    _write(pkg / "sub" / "tests" / "deep.py", "print('d')\n")
    _write(pkg / "conftest.py", "print('c')\n")
    _write(pkg / "sub" / "test_inline.py", "print('ti')\n")
    _write(pkg / "sub" / "inline_test.py", "print('it')\n")

    index = appsource.build_index(pkg, thread=False)

    assert sorted(index.modules) == [
        "app",
        "app.attestation",
        "app.backtesting.engine",
        "app.contest.runner",
        "app.contests",
        "app.core",
    ]
    assert index.limitations == []
    assert index.truncated is False


@pytest.mark.parametrize("stem", ["tests", "test", "testing"])
def test_test_module_files_are_excluded_from_index(tmp_path: Path, stem: str) -> None:
    pkg = tmp_path / "app"
    _write(pkg / f"{stem}.py", "VALUE = 1\n")

    index = appsource.build_index(pkg, thread=False)

    assert f"app.{stem}" not in index.modules


def test_scan_packages_excludes_test_modules_and_keeps_substring_matches(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "__init__.py")
    _write(pkg / "core.py", 'import os\nA = os.getenv("PROD_KEY")\n')
    _write(pkg / "attestation.py", 'import os\nB = os.getenv("ATTEST_KEY")\n')
    _write(pkg / "contests.py", 'import os\nC = os.getenv("CONTEST_KEY")\n')
    _write(pkg / "tests" / "test_x.py", 'import os\nT1 = os.getenv("TEST_KEY_1")\n')
    _write(pkg / "conftest.py", 'import os\nT2 = os.getenv("TEST_KEY_2")\n')
    _write(pkg / "test_a.py", 'import os\nT3 = os.getenv("TEST_KEY_3")\n')
    _write(pkg / "b_test.py", 'import os\nT4 = os.getenv("TEST_KEY_4")\n')
    _write(pkg / "testing" / "f.py", 'import os\nT5 = os.getenv("TEST_KEY_5")\n')

    found = appsource.scan_packages([pkg])

    assert [item.key for item in sorted(found, key=lambda f: f.key)] == ["ATTEST_KEY", "CONTEST_KEY", "PROD_KEY"]


def test_excluded_test_files_do_not_consume_max_files_budget(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    for n in range(5):
        _write(pkg / "tests" / f"test_{n}.py", f"T = {n}\n")
    _write(pkg / "z0.py", "Z = 0\n")
    _write(pkg / "z1.py", "Z = 1\n")

    index = appsource.build_index(pkg, max_files=2, thread=False)

    assert sorted(index.modules) == ["app.z0", "app.z1"]
    assert index.truncated is False


@pytest.mark.parametrize("stem", ["test_app", "app_test", "testing"])
def test_single_module_root_matching_test_predicate_is_indexed_and_evaluated(tmp_path: Path, stem: str) -> None:
    src = "import os\nasync def run():\n    os.system('true')\n"
    solo = _write(tmp_path / f"{stem}.py", src)
    ns: dict[str, Any] = {"__name__": stem}
    exec(compile(src, os.path.realpath(solo), "exec"), ns)
    app = object()

    root = appsource.resolve_package_root(app, {stem: _module(stem, solo, app=app, **ns)})
    assert root == solo

    index = appsource.build_index(root, thread=False)

    assert sorted(index.modules) == [stem]
    evaluation = fastapi_report.evaluate(app, [Endpoint("GET /run", ns["run"])], index)
    assert any("os.system" in f.message for f in evaluation.findings if f.rule_id == "FASTAPI-ASYNC-002")


def test_import_resolution_helpers_have_one_definition() -> None:
    for collector in ("security/rules_source.py", "pentesting/source_checks.py"):
        tree = ast.parse((SRC / "engine" / "collectors" / collector).read_text(encoding="utf-8"))
        defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}

        assert defined & {"_import_names", "_called_imported"} == set(), collector


@pytest.mark.parametrize(
    ("name", "path", "shown"),
    [
        ("shop.settings", "shop/settings.py", "shop/settings.py"),
        ("shop", "shop/__init__.py", "shop/__init__.py"),
        ("shop.config.prod", "shop/config.prod.py", "shop/config.prod.py"),
    ],
)
def test_the_source_file_of_a_module_under_a_relative_root_keeps_its_folder(name: str, path: str, shown: str):
    assert appsource.source_file(appsource.ModuleInfo(name, Path(path), ast.parse(""), (), ())) == shown


_LAUNCHER_COUNTER = itertools.count()


def _targets(app: object) -> tuple[object, ...]:
    return endpoint_targets(FastApiIntrospector(app))


_LAUNCHER_LIMITATION = "Base package taken from the launcher module; set SHARPIT_APP_PACKAGE."


@pytest.fixture
def launcher_app_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FastAPI, str, Path, str]]:
    """A launcher module outside the application package whose factory defines the routes."""
    seq = next(_LAUNCHER_COUNTER)
    pkg_name = f"launcher_repro_app_{seq}"
    launcher_name = f"c_launch_{seq}"
    pkg = tmp_path / pkg_name
    _write(pkg / "__init__.py")
    _write(
        pkg / "services.py",
        "class OrderService:\n    pass\nclass OrderRepo:\n    pass\nclass BillingService:\n    pass\n",
    )
    _write(
        pkg / "web.py",
        "from fastapi import FastAPI\n"
        "def build() -> FastAPI:\n"
        "    app = FastAPI()\n"
        "    @app.get('/hello')\n"
        "    def hello() -> dict[str, bool]:\n"
        "        return {'ok': True}\n"
        "    return app\n",
    )
    launcher_path = _write(
        tmp_path / f"{launcher_name}.py",
        f"from {pkg_name}.web import build\nclass LauncherMarker:\n    pass\napp = build()\n",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    launcher_mod = importlib.import_module(launcher_name)
    try:
        yield launcher_mod.app, launcher_name, launcher_path, pkg_name
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)


def test_resolve_package_root_reports_limitation_when_base_package_comes_from_launcher(
    launcher_app_layout: tuple[FastAPI, str, Path, str],
) -> None:
    app, _launcher_name, launcher_path, _pkg_name = launcher_app_layout
    reasons: list[str] = []
    app_reasons: list[str] = []

    root = appsource.resolve_package_root(app, sys.modules, reasons=reasons, endpoints=_targets(app))
    app_root = appsource.resolve_app_root(app, sys.modules, reasons=app_reasons, endpoints=_targets(app))

    assert root == launcher_path
    assert reasons == [_LAUNCHER_LIMITATION]
    assert app_root == launcher_path
    assert app_reasons == [_LAUNCHER_LIMITATION]


def test_pentesting_source_index_reports_launcher_base_package_limitation(
    launcher_app_layout: tuple[FastAPI, str, Path, str],
) -> None:
    app, _launcher_name, _launcher_path, _pkg_name = launcher_app_layout
    ctx = SharpitContext(SharpitSettings(), ACTIVATION, FastApiIntrospector(app))

    index = tools.pentesting_source_index(ctx)

    assert index is not None
    assert _LAUNCHER_LIMITATION in index.limitations

    clean_get = SyntheticResponse(status=404, headers={"x-content-type-options": ("nosniff",)}, body="")
    clean_options = SyntheticResponse(status=204, headers={}, body="")
    report = PentestingService().scan(
        clean_get,
        clean_options,
        masker=Masker(Exposure.MASKED, True),
        source_index=lambda: index,
    )

    assert report["scan"]["status"] == "PARTIAL"
    assert report["evidence"]["coverageComplete"] is False
    assert any(_LAUNCHER_LIMITATION in item for item in report["evidence"]["limitations"])


def test_no_launcher_note_for_single_module_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seq = next(_LAUNCHER_COUNTER)
    mod_name = f"solo_no_note_{seq}"
    solo = _write(
        tmp_path / f"{mod_name}.py",
        "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/items')\ndef items() -> list[int]:\n    return []\n",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    mod = importlib.import_module(mod_name)
    try:
        reasons: list[str] = []
        root = appsource.resolve_package_root(mod.app, sys.modules, reasons=reasons, endpoints=_targets(mod.app))
    finally:
        sys.modules.pop(mod_name, None)

    assert root == solo
    assert reasons == []


def test_no_launcher_note_for_python_dash_m_package(tmp_path: Path) -> None:
    pkg = _write(tmp_path / "dash_m_pkg" / "__init__.py").parent
    _write(pkg / "web.py", "def hello(): pass\n")
    _write(pkg / "__main__.py", "def main_route(): pass\n")

    def pkg_route() -> None:
        pass

    pkg_route.__module__ = "dash_m_pkg.web"

    def main_route() -> None:
        pass

    main_route.__module__ = "__main__"

    for endpoint in (pkg_route, main_route):
        app = FastAPI()
        app.get("/hello")(endpoint)
        main_mod = _module("__main__", pkg / "__main__.py", app=app, __package__="dash_m_pkg")
        modules: dict[str, object] = {
            "dash_m_pkg": _module("dash_m_pkg", pkg / "__init__.py", pkg),
            "dash_m_pkg.web": _module("dash_m_pkg.web", pkg / "web.py"),
            "__main__": main_mod,
        }
        reasons: list[str] = []

        root = appsource.resolve_package_root(app, modules, reasons=reasons, endpoints=_targets(app))

        assert root == pkg
        assert reasons == []


def test_no_launcher_note_when_app_package_is_set(
    launcher_app_layout: tuple[FastAPI, str, Path, str],
) -> None:
    app, launcher_name, launcher_path, pkg_name = launcher_app_layout
    for configured, expected_name in ((launcher_name, launcher_path.name), (pkg_name, pkg_name)):
        reasons: list[str] = []
        root = appsource.resolve_package_root(
            app, sys.modules, app_package=configured, reasons=reasons, endpoints=_targets(app)
        )

        assert root is not None
        assert root.name == expected_name
        assert reasons == []


def test_no_launcher_note_when_endpoints_come_only_from_third_party_router(tmp_path: Path) -> None:
    host_file = _write(tmp_path / "host_app.py", "app = None\n")
    ext_file = _write(tmp_path / "site-packages" / "thirdparty_pkg" / "router.py", "def ext(): pass\n")

    def ext_endpoint() -> dict[str, bool]:
        return {"ext": True}

    ext_endpoint.__module__ = "thirdparty_pkg.router"
    router = APIRouter()
    router.get("/ext")(ext_endpoint)
    app = FastAPI()
    app.include_router(router)
    modules: dict[str, object] = {
        "host_app": _module("host_app", host_file, app=app, FastAPI=FastAPI),
        "thirdparty_pkg": _module("thirdparty_pkg", ext_file.parent / "__init__.py", ext_file.parent),
        "thirdparty_pkg.router": _module("thirdparty_pkg.router", ext_file),
    }
    reasons: list[str] = []

    root = appsource.resolve_package_root(app, modules, reasons=reasons, endpoints=_targets(app))

    assert ext_endpoint in _targets(app)
    assert root == host_file
    assert reasons == []


def test_no_launcher_note_when_at_least_one_endpoint_is_in_detected_package(tmp_path: Path) -> None:
    host_file = _write(tmp_path / "mixed_host.py", "app = None\n")
    other_pkg = _write(tmp_path / "other_pkg" / "__init__.py").parent

    def own_route() -> None:
        pass

    own_route.__module__ = "mixed_host"

    def foreign_route() -> None:
        pass

    foreign_route.__module__ = "other_pkg.web"

    app = FastAPI()
    app.get("/own")(own_route)
    app.get("/foreign")(foreign_route)
    modules: dict[str, object] = {
        "mixed_host": _module("mixed_host", host_file, app=app),
        "other_pkg": _module("other_pkg", other_pkg / "__init__.py", other_pkg),
    }
    reasons: list[str] = []

    root = appsource.resolve_package_root(app, modules, reasons=reasons, endpoints=_targets(app))

    assert root == host_file
    assert reasons == []


def test_launcher_note_inspects_mounted_subapp_and_explicit_endpoints(tmp_path: Path) -> None:
    launcher_file = _write(tmp_path / "mount_launcher.py", "app = None\n")
    other_pkg = _write(tmp_path / "mounted_pkg" / "__init__.py").parent

    class CallableEndpoint:
        __module__ = "mounted_pkg.api"

        def __call__(self) -> None:
            raise AssertionError("endpoint must never be called")

    def target_fn(x: int) -> int:
        return x

    target_fn.__module__ = "mounted_pkg.api"
    partial_endpoint = functools.partial(target_fn, 1)

    sub = FastAPI()
    sub.get("/sub")(partial_endpoint)
    root_app = FastAPI()
    root_app.mount("/api", sub)
    modules: dict[str, object] = {
        "mount_launcher": _module("mount_launcher", launcher_file, app=root_app),
        "mounted_pkg": _module("mounted_pkg", other_pkg / "__init__.py", other_pkg),
    }

    mount_reasons: list[str] = []
    explicit_reasons: list[str] = []
    empty_explicit_reasons: list[str] = []

    assert (
        appsource.resolve_package_root(root_app, modules, reasons=mount_reasons, endpoints=_targets(root_app))
        == launcher_file
    )
    assert mount_reasons == [_LAUNCHER_LIMITATION]

    plain_app = object()
    plain_modules: dict[str, object] = {
        "mount_launcher": _module("mount_launcher", launcher_file, app=plain_app),
        "mounted_pkg": _module("mounted_pkg", other_pkg / "__init__.py", other_pkg),
    }
    assert (
        appsource.resolve_package_root(
            plain_app, plain_modules, reasons=explicit_reasons, endpoints=[CallableEndpoint()]
        )
        == launcher_file
    )
    assert explicit_reasons == [_LAUNCHER_LIMITATION]

    assert (
        appsource.resolve_package_root(root_app, modules, reasons=empty_explicit_reasons, endpoints=[]) == launcher_file
    )
    assert empty_explicit_reasons == []


def test_launcher_check_never_triggers_hostile_getattr(tmp_path: Path) -> None:
    launcher_file = _write(tmp_path / "safe_host.py", "app = None\n")

    class HostileApp:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"unexpected attribute access: {name}")

    app = HostileApp()
    modules: dict[str, object] = {"safe_host": _module("safe_host", launcher_file, app=app)}
    reasons: list[str] = []

    root = appsource.resolve_package_root(app, modules, reasons=reasons, endpoints=_targets(app))

    assert root == launcher_file
    assert reasons == []


def _app_context(app: object) -> SharpitContext:
    return SharpitContext(SharpitSettings(), ACTIVATION, FastApiIntrospector(app))


@pytest.fixture
def import_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., types.ModuleType]]:
    """Write ``files`` under a folder of ``tmp_path``, put the folder on ``sys.path`` and import ``name``."""
    before = set(sys.modules)

    def load(name: str, files: dict[str, str], folder: str = ".") -> types.ModuleType:
        for relative, text in files.items():
            _write(tmp_path / folder / relative, text)
        monkeypatch.syspath_prepend(str(tmp_path / folder))
        importlib.invalidate_caches()
        return importlib.import_module(name)

    yield load
    for key in set(sys.modules) - before:
        if str(tmp_path) in str(getattr(sys.modules[key], "__file__", "")):
            del sys.modules[key]


_ROUTER = "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/{0}')\ndef {0}() -> None: ...\n"
_INCLUDING_FACTORY = (
    "from fastapi import FastAPI\nfrom {0}.api import router\n"
    "def build() -> FastAPI:\n    app = FastAPI()\n    app.include_router(router)\n    return app\n"
)


def test_launcher_note_reads_the_routes_of_an_included_router(import_files: Callable[..., types.ModuleType]) -> None:
    files = {
        "incl_app/__init__.py": "",
        "incl_app/api.py": _ROUTER.format("orders"),
        "incl_app/web.py": _INCLUDING_FACTORY.format("incl_app"),
        "incl_launch.py": "from incl_app.web import build\napp = build()\n",
    }
    launcher = import_files("incl_launch", files)

    index = tools.pentesting_source_index(_app_context(launcher.app))

    assert index is not None
    assert index.limitations == [_LAUNCHER_LIMITATION]


def test_no_launcher_note_when_the_package_includes_its_own_router(
    import_files: Callable[..., types.ModuleType],
) -> None:
    main = (
        "from fastapi import FastAPI\nfrom good_app.api import router\nfrom good_sibling import ping\n"
        "app = FastAPI()\napp.include_router(router)\napp.get('/ping')(ping)\n"
    )
    files = {
        "good_app/__init__.py": "",
        "good_app/api.py": _ROUTER.format("orders"),
        "good_app/main.py": main,
        "good_sibling.py": "def ping() -> None: ...\n",
    }
    module = import_files("good_app.main", files)

    index = tools.pentesting_source_index(_app_context(module.app))

    assert index is not None
    assert index.limitations == []


def test_launcher_note_for_an_application_installed_in_site_packages(
    import_files: Callable[..., types.ModuleType],
) -> None:
    files = {
        "inst_app/__init__.py": "",
        "inst_app/api.py": _ROUTER.format("orders"),
        "inst_app/web.py": _INCLUDING_FACTORY.format("inst_app"),
    }
    import_files("inst_app", files, "site-packages")
    launcher = import_files("inst_launch", {"inst_launch.py": "from inst_app.web import build\napp = build()\n"})

    index = tools.pentesting_source_index(_app_context(launcher.app))

    assert index is not None
    assert index.limitations == [_LAUNCHER_LIMITATION]


def test_rest_api_scan_reports_the_launcher_limitation(
    launcher_app_layout: tuple[FastAPI, str, Path, str], tmp_path: Path
) -> None:
    app = launcher_app_layout[0]
    settings = SharpitSettings(state_dir=str(tmp_path / "state"))

    report = tools.rest_api_service(SharpitContext(settings, ACTIVATION, FastApiIntrospector(app))).scan()

    assert _LAUNCHER_LIMITATION in report["evidence"]["limitations"]


def test_error_contract_reports_the_launcher_limitation(
    launcher_app_layout: tuple[FastAPI, str, Path, str], tmp_path: Path
) -> None:
    app = launcher_app_layout[0]
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path / "state"))
    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            report = client.get("/sharpit/api/rest-api/error-contract").json()
    finally:
        handle.uninstall_capture()

    assert report.get("limitations") == [_LAUNCHER_LIMITATION]


def test_launcher_check_never_runs_a_host_class_property(tmp_path: Path) -> None:
    ran: list[str] = []

    class Hostile:
        @property
        def __class__(self) -> type:  # pyright: ignore[reportIncompatibleMethodOverride]
            ran.append("__class__")
            return Hostile

        def __call__(self) -> None:
            raise AssertionError("never called")

    app = FastAPI()
    app.mount("/legacy", Hostile())  # pyright: ignore[reportArgumentType]
    launcher = _module("hostile_host", _write(tmp_path / "hostile_host.py"), app=app)
    ran.clear()

    tools.pentesting_source_index(_app_context(app))
    mounted = list(ran)
    ran.clear()
    appsource.resolve_package_root(app, {"hostile_host": launcher}, endpoints=[Hostile()])

    assert mounted == []
    assert ran == []


def test_launcher_check_locates_each_module_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = object()
    pkg = _write(tmp_path / "many_pkg" / "__init__.py").parent
    endpoints: list[object] = []
    for _ in range(500):

        def route() -> None: ...

        route.__module__ = "many_pkg"
        endpoints.append(route)
    modules: dict[str, object] = {
        "many_pkg": _module("many_pkg", pkg / "__init__.py", pkg, app=app),
    }
    located: list[object] = []
    realpath = os.path.realpath

    def counted(path: Any, **options: Any) -> str:
        located.append(path)
        return realpath(path, **options)

    monkeypatch.setattr(os.path, "realpath", counted)
    appsource.resolve_package_root(app, modules, endpoints=endpoints)

    assert len(located) <= 1


def test_launcher_check_reads_the_module_of_a_cython_handler(tmp_path: Path) -> None:
    compiled = pytest.importorskip("sqlalchemy.engine._processors_cy")
    app = object()
    pkg = _write(tmp_path / "sqlalchemy" / "__init__.py").parent
    reasons: list[str] = []

    appsource.resolve_package_root(
        app,
        {"sqlalchemy": _module("sqlalchemy", pkg / "__init__.py", pkg, app=app)},
        reasons=reasons,
        endpoints=[compiled.int_to_boolean],
    )

    assert reasons == []


@pytest.mark.parametrize("service", [architecture_service, security_service, fastapi_service])
def test_each_advisor_hands_the_endpoints_to_the_launcher_check(
    service: Callable[[SharpitContext], Any], launcher_app_layout: tuple[FastAPI, str, Path, str], tmp_path: Path
) -> None:
    settings = SharpitSettings(state_dir=str(tmp_path / "state"))
    ctx = SharpitContext(settings, ACTIVATION, FastApiIntrospector(launcher_app_layout[0]))

    report = service(ctx).scan()

    assert any(_LAUNCHER_LIMITATION in item for item in report["evidence"]["limitations"])


def test_launcher_check_reads_websocket_endpoints() -> None:
    app = FastAPI()

    async def feed() -> None: ...

    app.websocket("/feed")(feed)

    assert feed in _targets(app)


def test_unreadable_routes_give_no_endpoints() -> None:
    class Broken:
        def _entries(self) -> None:
            raise RuntimeError("framework drift")

    assert endpoint_targets(Broken()) == ()


_BROKEN_FILE_APP = (
    "from fastapi import FastAPI, Request\napp = FastAPI()\n"
    "@app.get('/items')\ndef items() -> list[int]:\n    return []\n"
)
_HOST_HANDLER = "@app.exception_handler(ValueError)\ndef refused(request: Request, exc: ValueError) -> None: ...\n"


@pytest.mark.parametrize(
    ("name", "handler", "noted"), [("clean_rest", "", False), ("handler_rest", _HOST_HANDLER, True)]
)
def test_rest_api_scan_notes_an_unread_file_only_when_it_judges_error_handlers(
    import_files: Callable[..., types.ModuleType], tmp_path: Path, name: str, handler: str, noted: bool
) -> None:
    files = {f"{name}/__init__.py": "", f"{name}/main.py": _BROKEN_FILE_APP + handler, f"{name}/broken.py": "def (:\n"}
    module = import_files(f"{name}.main", files)
    settings = SharpitSettings(state_dir=str(tmp_path / "state"))

    report = tools.rest_api_service(SharpitContext(settings, ACTIVATION, FastApiIntrospector(module.app))).scan()

    assert any("broken.py" in item for item in report["evidence"]["limitations"]) is noted
    assert report["scan"]["status"] == ("PARTIAL" if noted else "SCANNED")
