"""Bounded, read-only index of the host application's source (spec §4.2). Never imports or executes it.

Every source reader resolves the app's root through ``resolve_package_root`` (module globals in ``sys.modules`` only)
and reads it through ``build_index``: ``os.scandir``, ``realpath`` + ``commonpath`` containment, ``S_ISREG`` before
opening, bounded files and bytes, parse errors recorded as limitations. Config's getenv scan lives here too.
"""

from __future__ import annotations

import ast
import functools
import io
import os
import stat
import sys
import sysconfig
import threading
import time
import tokenize
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FunctionType, GetSetDescriptorType, MemberDescriptorType, MethodType, ModuleType
from typing import Any, cast

MAX_FILES = 2000
WALL_BUDGET_S = 10.0
MAX_FILE_BYTES = 524_288
_SKIP_DIRS = frozenset({".venv", "venv", "node_modules", "__pycache__", "site-packages"})
_TEST_SEGMENTS = frozenset({"tests", "test", "testing"})
_READ_ERRORS = (OSError, SyntaxError, ValueError, LookupError, RecursionError, MemoryError)
_PACKAGE_INIT = "__init__.py"


def _is_test_filename(filename: str) -> bool:
    return filename == "conftest.py" or (
        filename.endswith(".py")
        and (Path(filename).stem in _TEST_SEGMENTS or filename.startswith("test_") or filename.endswith("_test.py"))
    )


@dataclass(frozen=True)
class ModuleInfo:
    name: str
    path: Path
    tree: ast.Module
    imports: tuple[str, ...]
    functions: tuple[str, ...]


@dataclass
class SourceIndex:
    modules: dict[str, ModuleInfo] = field(default_factory=dict[str, ModuleInfo])
    excluded_tests: frozenset[str] = frozenset()
    limitations: list[str] = field(default_factory=list[str])
    truncated: bool = False


# ---- the one package-root resolver -----------------------------------------------------------------------------


PYPROJECT = "pyproject.toml"
BUILD_FILES = (PYPROJECT, "setup.cfg", "setup.py", "tox.ini")  # requirements*.txt is matched by name
LAUNCHER_BASE_PACKAGE_LIMITATION = "Base package taken from the launcher module; set SHARPIT_APP_PACKAGE."
_NON_APP_TOP_MODULES = frozenset({"sharpit", "fastapi", "starlette", "flask", "werkzeug", "builtins", "__main__"})
_MAX_ENDPOINT_UNWRAP = 8
_SITE_DIRS = frozenset({"site-packages", "dist-packages"})
_TYPE_DICT: Any = type.__dict__["__dict__"]  # C getters: a metaclass cannot replace them
_TYPE_MODULE: Any = type.__dict__["__module__"]


def _roots(*keys: str) -> tuple[str, ...]:
    paths = sysconfig.get_paths()
    return tuple(
        dict.fromkeys(
            os.path.normcase(os.path.realpath(path)) for key in keys if isinstance(path := paths.get(key), str) and path
        )
    )


_STDLIB_ROOTS = _roots("stdlib", "platstdlib")
_SITE_ROOTS = _roots("purelib", "platlib")


def _unwrap_endpoint(endpoint: object) -> object:
    target: object = endpoint
    seen: set[int] = set()
    for _ in range(_MAX_ENDPOINT_UNWRAP):
        if id(target) in seen:
            break
        seen.add(id(target))
        if type(target) is functools.partial:
            target = cast("functools.partial[object]", target).func
        elif type(target) is FunctionType:
            wrapped = vars(target).get("__wrapped__")
            if type(wrapped) is not FunctionType:
                break
            target = wrapped
        elif type(target) is MethodType:
            target = object.__getattribute__(target, "__func__")
        else:
            break
    return target


def _endpoint_module(endpoint: object) -> str | None:
    """The module that defines ``endpoint``; type checks only, so no host ``__class__`` or metaclass property runs."""
    target = _unwrap_endpoint(endpoint)
    owner = target if issubclass(type(target), type) else type(target)
    if owner is not target:
        slot = _TYPE_DICT.__get__(owner).get("__module__")
        if type(slot) in (MemberDescriptorType, GetSetDescriptorType):  # a function, a built-in or a Cython handler
            mod = slot.__get__(target)
            return mod if type(mod) is str and mod else None
    mod = _TYPE_MODULE.__get__(owner)
    return mod if type(mod) is str and mod else None


def _is_installed(path: Path) -> bool | None:
    """True under site-packages, None in the standard library, False for the host's own code."""
    if _SITE_DIRS & set(path.parts):
        return True
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError, RuntimeError):
        return False
    if any(_inside(real, root) for root in _SITE_ROOTS):  # before the stdlib, whose directory can hold site-packages
        return True
    return None if any(_inside(real, root) for root in _STDLIB_ROOTS) else False


def _package_of(mod_name: str, modules: Mapping[str, object]) -> tuple[str, bool] | None:
    """(top-level package, installed) of an endpoint's module; None for the framework and the standard library."""
    top = mod_name.partition(".")[0]
    if not top or top in _NON_APP_TOP_MODULES:
        return None
    for candidate in (mod_name, top):
        mod = modules.get(candidate)
        if type(mod) is ModuleType and (path := _loaded_location(mod, compiled=True)) is not None:
            installed = _is_installed(path)
            return None if installed is None else (top, installed)
    return None if top in sys.stdlib_module_names else (top, False)


def _builds_app(top: str, app: object, modules: Mapping[str, object]) -> bool:
    """A loaded module of ``top`` holds the app's class or its framework: the package creates the app itself.

    shortcut: a launcher importing the class for an annotation only counts too; read the source if that is reported.
    """
    app_type = type(app)
    framework_name = (_endpoint_module(app_type) or "").partition(".")[0]
    framework = modules.get(framework_name) if framework_name in _NON_APP_TOP_MODULES else None
    return any(
        value is app_type or (framework is not None and value is framework)
        for name, module in tuple(modules.items())
        if name.partition(".")[0] == top and type(module) is ModuleType
        for value in tuple(vars(module).values())
    )


def _is_launcher_base_package(
    top: str, app: object, modules: Mapping[str, object], endpoints: Sequence[object]
) -> bool:
    """True when ``top`` defines none of the endpoints and another package looks like the application.

    The host's own code outside ``top`` always does. Installed code does only when ``top`` does not create the app:
    a host that builds its app and includes a third-party router is the application.
    """
    names = {_endpoint_module(endpoint) for endpoint in endpoints}  # each module is located once, not each route
    if "__main__" in names:
        names = (names - {"__main__"}) | {_main_package(modules)}
    packages = {found for name in names if name and (found := _package_of(name, modules)) is not None}
    if not packages or any(package == top for package, _ in packages):
        return False
    return any(not installed for _, installed in packages) or not _builds_app(top, app, modules)


def _holder(app: object, modules: Mapping[str, object]) -> str | None:
    """Shortest name of a loaded module whose globals hold ``app``: ``vars()`` only, never getattr or a module hook."""
    names = [
        name
        for name, module in tuple(modules.items())
        if type(module) is ModuleType
        and name.partition(".")[0] != "sharpit"
        and any(value is app for value in tuple(vars(module).values()))
    ]
    real = [n for n in names if n != "__main__"]  # `python run.py` re-exporting myapp.main:app: __main__ is not the app
    return min(real or names, key=lambda n: (len(n), n), default=None)


def _main_package(modules: Mapping[str, object]) -> str | None:
    """``python -m pkg``: ``__main__.__package__`` names the package (read with ``vars()``); a script has none."""
    main = modules.get("__main__")
    package = vars(main).get("__package__") if type(main) is ModuleType else None
    return package if isinstance(package, str) and package else None


def _loaded_location(module: ModuleType, *, compiled: bool = False) -> Path | None:
    """Where a loaded module lives, from ``vars()`` only: a ``.py`` file, or any file when ``compiled``."""
    namespace = vars(module)
    paths = namespace.get("__path__")
    if paths is not None:
        try:
            first = next((p for p in paths if isinstance(p, str)), None)
        except Exception:  # noqa: BLE001 - a custom __path__ object: degrade; never crash the host
            return None
        return Path(first) if first else None
    file = namespace.get("__file__")
    return Path(file) if isinstance(file, str) and file and (compiled or file.endswith(".py")) else None


def _search(top: str, search_path: Sequence[object]) -> Path | None:
    """Python's lookup order for a top-level name on disk (stat calls only): a package or module beats a namespace."""
    namespace: Path | None = None
    for entry in search_path:
        if not isinstance(entry, str):
            continue
        base = Path(entry or ".")
        if (base / top / _PACKAGE_INIT).is_file():
            return base / top
        if (base / f"{top}.py").is_file():
            return base / f"{top}.py"
        if namespace is None and (base / top).is_dir():
            namespace = base / top
    return namespace


def resolve_package_root(
    app: object,
    modules: Mapping[str, object],
    *,
    app_package: str | None = None,
    search_path: Sequence[object] = (),  # sys.path may hold a non-str entry: skipped
    reasons: list[str] | None = None,
    endpoints: Sequence[object] = (),
) -> Path | None:
    """The app's top-level package directory, or its file for a single-module app; None with a reason appended.

    An explicit ``app_package`` wins; else the module holding ``app`` in its globals (``type(app).__module__`` would
    name the framework; ``__main__`` only when nothing else holds it, then its ``__package__`` for ``python -m``).
    Both resolve through ``modules`` only, then through ``search_path`` on disk when the caller passes one (config's
    explicit ``config_scan`` names); never ``find_spec``, which imports parents. ``endpoints`` are the route targets
    of ``engine/endpoints.py``; without them the launcher check has nothing to judge.
    """
    notes = reasons if reasons is not None else []
    name = app_package or (_holder(app, modules) if app is not None else None)
    if not name:
        notes.append("no loaded module holds the application and app_package is not set")
        return None
    if name.partition(".")[0] == "__main__" and (name := _main_package(modules)) is None:
        notes.append("the application is defined in __main__ (a script run directly): not scanned; set app_package")
        return None
    top = name.partition(".")[0]
    module = modules.get(top)
    root = _loaded_location(module) if type(module) is ModuleType else _search(top, search_path)
    if root is None:
        notes.append(f"package {top!r} is not imported and has no source location (sharpit never imports it)")
    elif not app_package and _is_launcher_base_package(top, app, modules, endpoints):
        notes.append(LAUNCHER_BASE_PACKAGE_LIMITATION)
    return root


def resolve_app_root(
    app: object,
    modules: Mapping[str, object],
    *,
    app_package: str | None = None,
    search_path: Sequence[object] = (),
    reasons: list[str] | None = None,
    endpoints: Sequence[object] = (),
) -> Path | None:
    """The app package directory (parent of ``__init__.py`` when seen as a file), or file for single-module apps."""
    root = resolve_package_root(
        app, modules, app_package=app_package, search_path=search_path, reasons=reasons, endpoints=endpoints
    )
    if root is not None and root.name == _PACKAGE_INIT:
        return root.parent
    return root


# ---- pyproject locator and TOML coercion helpers ----------------------------------------------------------------


def as_dict(val: object) -> dict[str, object]:
    """Safely coerce a TOML section value to dict[str, object]."""
    if isinstance(val, dict):
        d = cast("dict[object, object]", val)
        return {str(k): v for k, v in d.items()}
    return {}


def as_str_list(val: object) -> list[str]:
    """Safely coerce a TOML array value to list[str]."""
    if isinstance(val, (list, tuple)):
        s = cast("Sequence[object]", val)
        return [str(x) for x in s]
    return []


def as_str_tuple(val: object) -> tuple[str, ...]:
    """Safely coerce a TOML array value to tuple[str, ...]."""
    if isinstance(val, (list, tuple)):
        s = cast("Sequence[object]", val)
        return tuple(str(x) for x in s)
    return ()


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except (OSError, ValueError, RuntimeError):
        return False


def _has_requirements(directory: Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            names = [Path(entry.path) for entry in entries if requirements_name(entry.name)]
    except (OSError, ValueError, RuntimeError):
        return False
    return any(_is_file(path) for path in names)


def requirements_name(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith("requirements") and lowered.endswith(".txt")


def _has_build_file(directory: Path) -> bool:
    return any(_is_file(directory / name) for name in BUILD_FILES) or _has_requirements(directory)


def _is_stopped(current: Path, home: Path | None) -> bool:
    return (
        (home is not None and current == home)
        or current.parent == current
        or any(p in ("site-packages", "dist-packages") for p in current.parts)
    )


def find_project_root(package_root: Path | None) -> Path | None:
    """The nearest ancestor of the app package holding a build file (at most 5 levels up).

    Never crosses site-packages/dist-packages, never returns the filesystem root or the user's home.
    Returns None when not found or on symlink loops / errors.
    """
    if package_root is None:
        return None
    try:
        resolved = package_root.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if any(p in ("site-packages", "dist-packages") for p in resolved.parts):
        return None
    try:
        home: Path | None = Path.home().resolve()
    except (OSError, ValueError, RuntimeError):
        home = None

    current = resolved.parent
    for _ in range(5):
        if _is_stopped(current, home):
            break
        if _has_build_file(current):
            return current
        try:
            current = current.parent.resolve()
        except (OSError, ValueError, RuntimeError):
            break
    return None


def find_pyproject_path(package_root: Path, sys_path: Sequence[object] = ()) -> Path | None:
    """The ``pyproject.toml`` of the sys.path entry holding ``package_root``, or that entry's parent for a src/ layout.

    Spec §5.5, §14: nowhere else. The holding entry is the root's own parent directory; an ancestor entry does not
    hold the package, and nothing is read when the holding entry is not on ``sys_path`` or is under site-packages or
    dist-packages.
    """
    try:
        resolved = package_root.resolve()
        if any(p in ("site-packages", "dist-packages") for p in resolved.parts):
            return None
        holder = resolved.parent
        on_path = any(isinstance(e, str) and e and Path(e).resolve() == holder for e in sys_path)
    except (OSError, ValueError, RuntimeError):
        return None
    if not on_path:
        return None
    candidates = [holder / PYPROJECT]
    if holder.name == "src":
        candidates.append(holder.parent / PYPROJECT)
    return next((c for c in candidates if c.is_file()), None)


# ---- the bounded index -----------------------------------------------------------------------------------------


def _inside(real: str, real_root: str) -> bool:
    """``real`` (already a realpath) is under ``real_root`` (a normcased realpath)."""
    real = os.path.normcase(real)
    try:
        return os.path.commonpath([real, real_root]) == real_root
    except ValueError:  # another drive
        return False


def _module_name(root: Path, path: Path) -> str:
    parts = path.relative_to(root.parent).with_suffix("").parts
    return ".".join(parts[:-1] if len(parts) > 1 and parts[-1] == "__init__" else parts)


def _from_target(node: ast.ImportFrom, parts: list[str]) -> str | None:
    """The absolute module of a ``from`` import, None if it climbs out of ``parts``."""
    keep = len(parts) - node.level + 1
    if node.level and keep <= 0:
        return None
    base = parts[:keep] if node.level else []
    return ".".join([*base, node.module] if node.module else base)


def _imports(tree: ast.Module, package: str) -> tuple[str, ...]:
    """Absolute names of every import; a relative one is resolved against ``package``, dropped if it climbs out."""
    parts = package.split(".") if package else []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and (target := _from_target(node, parts)):
            found.append(target)
    return tuple(dict.fromkeys(found))


def import_names(tree: ast.Module, module: str) -> tuple[set[str], dict[str, str]]:
    """The local names bound to ``module``, and its ``from`` imports as local name to member name."""
    modules: set[str] = set()
    members: dict[str, str] = {}
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            modules.update(
                alias.asname or alias.name.split(".")[0]
                for alias in statement.names
                if alias.name == module or (alias.asname is None and alias.name.startswith(f"{module}."))
            )
        elif isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module == module:
            members.update((alias.asname or alias.name, alias.name) for alias in statement.names)
    return modules, members


def called_imported(func: ast.expr, modules: set[str], members: dict[str, str], names: frozenset[str]) -> bool:
    """Whether ``func`` is one of ``names``, called through the bindings ``import_names`` returned."""
    if isinstance(func, ast.Name):
        return members.get(func.id) in names
    return (
        isinstance(func, ast.Attribute)
        and func.attr in names
        and isinstance(func.value, ast.Name)
        and func.value.id in modules
    )


def source_file(module: ModuleInfo) -> str:
    """The module's path from its top package's parent (shop/settings.py)."""
    parts = module.path.parts
    for depth in range(1, len(parts) + 1):
        names = [*parts[-depth:-1], parts[-1].removesuffix(".py")]
        if len(names) > 1 and names[-1] == "__init__":
            names.pop()
        if ".".join(names) == module.name:
            return "/".join(parts[-depth:])
    return parts[-1]


def _parse(path: str, max_file_bytes: int) -> ast.Module | str:
    """The parsed module, or why it was skipped."""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return "not a regular file"
        if info.st_size > max_file_bytes:
            return f"larger than {max_file_bytes} bytes"
        with open(path, "rb") as handle:
            data = handle.read(max_file_bytes + 1)
        if len(data) > max_file_bytes:  # a pseudo-file stats as 0 bytes; a file can grow after the stat
            return f"larger than {max_file_bytes} bytes"
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        # undecodable bytes are replaced, as 0.3.0's getenv scan did: one bad comment must not hide a file
        return ast.parse(data.decode(encoding, errors="replace"), filename=path)
    except _READ_ERRORS as exc:
        return type(exc).__name__


def _add(index: SourceIndex, root: Path, path: Path, real: str, max_file_bytes: int) -> None:
    """Parse ``path`` (``real`` is its realpath, already checked inside the root) into the index."""
    tree = _parse(real, max_file_bytes)
    if isinstance(tree, str):
        index.limitations.append(f"{path}: {tree}")
        return
    name = _module_name(root, path)
    package = name if path.name == _PACKAGE_INIT else name.rpartition(".")[0]
    functions = tuple(n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    index.modules.setdefault(name, ModuleInfo(name, path, tree, _imports(tree, package), functions))


def _entries(index: SourceIndex, directory: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as found:
            return sorted(found, key=lambda e: e.name)
    except OSError as exc:
        index.limitations.append(f"{directory}: {type(exc).__name__}")
        return []


def _stop(index: SourceIndex, reason: str) -> None:
    index.truncated = True
    index.limitations.append(reason)


def _note_dir(
    root: Path,
    rel_parts: tuple[str, ...],
    entry: os.DirEntry[str],
    subdirs: list[Path],
    excluded_tests: set[str],
) -> None:
    if entry.name in _TEST_SEGMENTS:
        excluded_tests.add(".".join((root.name, *rel_parts, entry.name)))
    elif entry.name not in _SKIP_DIRS:
        subdirs.append(Path(entry.path))


def _untrusted_entry(entry: os.DirEntry[str], real: str, real_root: str) -> bool:
    return entry.is_symlink() or entry.is_junction() or not _inside(real, real_root)


def _python_files(
    index: SourceIndex,
    root: Path,
    directory: Path,
    real_root: str,
    deadline: float,
    subdirs: list[Path],
    excluded_tests: set[str],
) -> Iterator[tuple[Path, str] | None]:
    """Each ``.py`` file of ``directory`` with its realpath, its subdirectories into ``subdirs``; None: out of time."""
    rel_parts = directory.relative_to(root).parts
    for entry in _entries(index, directory):
        if time.monotonic() >= deadline:  # per entry: a deep tree without .py files must stop too
            yield None
            return
        real = os.path.realpath(entry.path)
        if _untrusted_entry(entry, real, real_root):
            continue  # never followed; containment also catches a link the entry flags miss
        if entry.is_dir(follow_symlinks=False):
            _note_dir(root, rel_parts, entry, subdirs, excluded_tests)
            continue
        if not entry.name.endswith(".py"):
            continue
        if _is_test_filename(entry.name):
            excluded_tests.add(".".join((root.name, *rel_parts, Path(entry.name).stem)))
            continue
        yield Path(entry.path), real


def _fill(index: SourceIndex, root: Path, max_files: int, max_file_bytes: int, deadline: float) -> None:
    real_root = os.path.normcase(os.path.realpath(root))
    if not os.path.isdir(real_root):  # a single-module app: that file only
        _add(index, root, root, os.path.realpath(root), max_file_bytes)
        return
    attempted = 0  # every .py file opened or refused counts, parsed or not
    excluded_tests: set[str] = set()
    stack = [root]
    try:
        while stack:
            subdirs: list[Path] = []
            for found in _python_files(index, root, stack.pop(), real_root, deadline, subdirs, excluded_tests):
                if found is None:
                    return _stop(index, f"stopped by the wall budget after {attempted} files")
                if attempted >= max_files:
                    return _stop(index, f"stopped at {max_files} files (bounds: {max_files} files)")
                attempted += 1
                _add(index, root, *found, max_file_bytes)
            stack += reversed(subdirs)  # pre-order, sorted: files of a directory before its subdirectories
    finally:
        index.excluded_tests = frozenset(excluded_tests)
    return None


def _guarded_fill(index: SourceIndex, root: Path, max_files: int, max_file_bytes: int, deadline: float) -> None:
    try:
        _fill(index, root, max_files, max_file_bytes, deadline)
    except Exception as exc:  # noqa: BLE001 - defensive: a scan failure is a limitation; never a crash
        index.limitations.append(f"source scan failed: {type(exc).__name__}")


def build_index(
    root: Path,
    *,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    wall_budget_s: float = WALL_BUDGET_S,
    thread: bool = True,
) -> SourceIndex:
    """Index ``root`` (a package directory or one ``.py`` file) in a worker thread under a wall budget.

    ``thread=False`` runs on the caller's thread (config: its spec §14 exemption is attributed to the calling frame).
    The returned index is the caller's to drop; nothing here keeps it.
    """
    index = SourceIndex()
    deadline = time.monotonic() + wall_budget_s
    if not thread:
        _guarded_fill(index, root, max_files, max_file_bytes, deadline)
        return index
    args = (index, root, max_files, max_file_bytes, deadline)
    worker = threading.Thread(target=_guarded_fill, args=args, name="sharpit-appsource", daemon=True)
    worker.start()
    worker.join(wall_budget_s + 1.0)
    if worker.is_alive():  # one file outlived the budget: its partial index is not trusted
        return SourceIndex(limitations=[f"source scan exceeded its {wall_budget_s}s wall budget"], truncated=True)
    return index


# ---- config's getenv scan (moved from collectors/config/getenv_scan.py) ----------------------------------------


@dataclass
class GetenvFinding:
    key: str
    default: str | None
    location: str


def _is_os_attr(node: ast.expr, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _literal_key(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _literal_default(call: ast.Call) -> str | None:
    # Non-literal defaults stay None: never evaluated.
    arg = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "default"), None)
    if isinstance(arg, ast.Constant) and arg.value is not None:
        return str(arg.value)
    return None


def _os_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Local names bound by ``from os import environ`` / ``from os import getenv``."""
    environ_names: set[str] = set()
    getenv_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os" and node.level == 0:
            for alias in node.names:
                if alias.name == "environ":
                    environ_names.add(alias.asname or "environ")
                elif alias.name == "getenv":
                    getenv_names.add(alias.asname or "getenv")
    return environ_names, getenv_names


def _is_getenv(func: ast.expr, getenv_names: set[str], is_environ: Callable[[ast.expr], bool]) -> bool:
    return (
        _is_os_attr(func, "getenv")
        or (isinstance(func, ast.Name) and func.id in getenv_names)
        or (isinstance(func, ast.Attribute) and func.attr == "get" and is_environ(func.value))
    )


def getenv_findings(tree: ast.Module, location: str) -> list[GetenvFinding]:
    """Literal-key ``os.getenv``/``os.environ`` reads in one parsed module; ``location`` prefixes each line."""
    environ_names, getenv_names = _os_aliases(tree)

    def is_environ(n: ast.expr) -> bool:
        return _is_os_attr(n, "environ") or (isinstance(n, ast.Name) and n.id in environ_names)

    found: list[GetenvFinding] = []
    for node in ast.walk(tree):
        key: str | None = None
        default: str | None = None
        line = 0
        if isinstance(node, ast.Call) and node.args:
            if _is_getenv(node.func, getenv_names, is_environ):
                key, default, line = _literal_key(node.args[0]), _literal_default(node), node.lineno
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and is_environ(node.value):
            key, line = _literal_key(node.slice), node.lineno
        if key is not None:
            found.append(GetenvFinding(key, default, f"{location}:{line}"))
    return found


def scan_packages(roots: Sequence[Path]) -> list[GetenvFinding]:
    """Getenv reads under each root; location is ``<path relative to the root's parent>:<line>``. The index is
    dropped when this returns (spec §4.2: only the report is cached)."""
    findings: list[GetenvFinding] = []
    for root in roots:
        if not root.exists():
            continue
        index = build_index(root, thread=False)
        for module in index.modules.values():
            findings += getenv_findings(module.tree, module.path.relative_to(root.parent).as_posix())
    return findings
