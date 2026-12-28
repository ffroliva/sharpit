"""Module boundaries, checked on every run (Spring Modulith style). AGENTS.md "Architecture rules" lists the same rules.

1. The engine is framework-free: no FastAPI, Starlette or Flask import (a ``TYPE_CHECKING`` block is allowed).
2. Dependencies point inward: the engine never imports the adapters (``sharpit.fastapi``, ``sharpit.flask``,
   ``sharpit.pytest_plugin`` or ``sharpit.ui``); no module outside ``sharpit/cli/`` imports ``sharpit.cli``; modules
   under ``sharpit/cli/`` import only the standard library and ``sharpit.cli``, not even for a type.
3. Each collector under ``engine/collectors/`` is a module of its own and never imports another collector. Shared
   code goes in the engine (``context``, ``paging``, ``spi``, ...), not in a sibling collector. Inside the Runtime
   Insights collector the same holds per kind: a module under ``insights/kinds/`` never imports another kind.
4. Gatekeepers: Flask, an optional dependency or a network client is imported only by its named gatekeeper file or
   package, so the rest of the package works without it (CI's ``no-sqlalchemy`` job). ``urllib.request`` is limited to
   ``engine/collectors/vulns/osv.py``, ``engine/collectors/vulns/epss.py``,
   ``engine/collectors/vulns/provider_transport.py`` and ``cli/client.py``; ``http.client`` is
   limited to the same files except EPSS. ``ssl`` is limited to the provider transport, which may only call
   ``ssl.create_default_context()``: a host can switch off the checks of urllib's default context, and requests with
   a credential must not depend on them. The CLI imports only the named
   standard-library modules in ``CLI_STDLIB`` below.
5. Interpreter state (0.5.0 spec §4.4, §9): calls that change it (``tracemalloc.start``, ``gc.callbacks`` mutation,
   ``sys.settrace``/``setprofile``, ``sys.monitoring.use_tool_id``, ...) only in the test-session modules. Call
   sites, not imports: a ``gc.get_objects()`` heap walk stays legal anywhere. One file outside them,
   ``engine/sensors/gc_pauses.py``, may append its callback to ``gc.callbacks`` and remove it, and nothing else.
"""

from __future__ import annotations

import ast
import functools
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
ENGINE = SRC / "sharpit" / "engine"
COLLECTORS = ENGINE / "collectors"
FRAMEWORKS = ("fastapi", "starlette", "flask")
ADAPTERS = ("sharpit.fastapi", "sharpit.flask", "sharpit.pytest_plugin", "sharpit.ui")
GATEKEEPERS: dict[str, set[str]] = {
    "sqlalchemy": {"sharpit/engine/sqla"},  # a package: every module under engine/sqla/ (0.5.0 spec §4.1)
    "sqlite3": {"sharpit/engine/sources/sqlite.py"},
    "alembic": set(),
    "pydantic_settings": {"sharpit/engine/collectors/config/settings_source.py"},
    "flask": {"sharpit/flask"},
    "dotenv": {"sharpit/engine/collectors/config/settings_source.py"},
    "opentelemetry": {"sharpit/engine/otel.py"},
    "prometheus_client": {"sharpit/engine/collectors/metrics/prometheus.py"},
    "urllib.request": {
        "sharpit/engine/collectors/vulns/osv.py",
        "sharpit/engine/collectors/vulns/epss.py",
        "sharpit/engine/collectors/vulns/provider_transport.py",
        "sharpit/cli/client.py",
    },
    "http.client": {
        "sharpit/engine/collectors/vulns/osv.py",
        "sharpit/engine/collectors/vulns/provider_transport.py",
        "sharpit/cli/client.py",
    },
    "subprocess": {
        "sharpit/engine/collectors/alembic_cli.py",  # python -m alembic, the Alembic migrate action only (W8 M1)
    },
    "socket": set(),
    "_socket": set(),
    "ssl": {"sharpit/engine/collectors/vulns/provider_transport.py"},  # see ``tls_violations``
    "_ssl": set(),
    "apscheduler": {"sharpit/engine/collectors/scheduled/apscheduler.py"},  # observed via sys.modules (W5b lane C)
    "celery": {"sharpit/engine/collectors/scheduled/celery.py"},
    "arq": {"sharpit/engine/collectors/scheduled/arq.py"},
    "smtplib": {"sharpit/engine/capture/mail.py"},
    "aiosmtplib": {"sharpit/engine/capture/mail.py"},
    "httpx": set(),  # wrapped via sys.modules, as the next three
    "requests": set(),
    "urllib3": set(),
    "aiohttp": set(),
    "jinja2": set(),  # watched through sys.modules
    "cryptography": set(),  # watched through sys.modules, as the next two
    "Crypto": set(),
    "Cryptodome": set(),
    "pytest": {"sharpit/pytest_plugin"},
    "_pytest": {"sharpit/pytest_plugin"},
}
# Add a standard-library module here only when a CLI plan task requires it.
CLI_STDLIB = frozenset(
    {
        "__future__",  # Tasks 1-7: postponed annotations
        "argparse",  # Task 5: command tree and global options
        "collections.abc",  # Tasks 2-7: collection and callable type annotations
        "dataclasses",  # Tasks 2, 3 and 5: client, outcome and options records
        "enum",  # Task 3: exit codes and outcome values
        "importlib",  # Task 4: bundled manifest resources
        "json",  # Tasks 2, 4 and 7: HTTP bodies, manifest and JSON output
        "os",  # Task 5: environment options and NO_COLOR
        "re",  # Task 6: fail-on parsing
        "sys",  # Tasks 5 and 7: process arguments, streams and version output
        "traceback",  # Task 5: verbose diagnostics for unexpected failures
        "time",  # Task 2: request timeout accounting
        "threading",  # Task 2: enforce a deadline across response headers and bodies
        "typing",  # Tasks 2-7: public type annotations
        "urllib.parse",  # Task 5: URL normalization
    }
)


# a dotted call (or assignment target) that changes interpreter state; reads such as gc.get_objects() are not here
_GC_CALLBACKS = ("append", "extend", "insert", "remove", "pop", "clear", "__setitem__", "__delitem__", "__iadd__")
_MONITORING = (
    "use_tool_id",
    "free_tool_id",
    "clear_tool_id",
    "register_callback",
    "set_events",
    "set_local_events",
    "restart_events",
)
_PROCESS_STATE_PREFIXES = ("os.spawn", "os.exec")
INTERPRETER_STATE_CALLS: frozenset[str] = frozenset(
    {
        "tracemalloc.start",
        "tracemalloc.stop",
        "tracemalloc.clear_traces",
        "gc.callbacks",
        *(f"gc.callbacks.{m}" for m in _GC_CALLBACKS),
        "gc.set_threshold",
        "gc.disable",
        "gc.enable",
        "gc.freeze",
        "gc.unfreeze",
        "gc.set_debug",
        "sys.settrace",
        "sys.setprofile",
        "sys.addaudithook",
        "os.system",
        "threading.settrace",
        "threading.setprofile",
        "threading.settrace_all_threads",
        "threading.setprofile_all_threads",
        *(f"sys.monitoring.{m}" for m in _MONITORING),
    }
)
RUNTIME_STATE_MODULES = {"sharpit/engine/sensors"}
SESSION_MODULES = {"sharpit/pytest_plugin", "sharpit/engine/testsession"}
# the one callback that measures collections while the application serves: this file, and only these two calls
GC_PAUSE_SENSOR = "sharpit/engine/sensors/gc_pauses.py"
_GC_PAUSE_CALLS = frozenset({"gc.callbacks.append", "gc.callbacks.remove"})
_STRICT_RUNTIME_STATE_CALLS = frozenset(
    {
        "sys.addaudithook",
        "sys.monitoring",
        *(f"sys.monitoring.{name}" for name in _MONITORING),
        "os.system",
    }
)


def _rel(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _within(name: str, packages: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(f"{p}.") for p in packages)


def _names_a_module(source: str, name: str) -> bool:
    """Whether ``from source import name`` imports a module. A ``sharpit`` name is one only when a file or package of
    that name exists under ``SRC``. A library's is read as one when ``source`` is its top level (``from urllib import
    request``); deeper, ``from sqlalchemy.engine import Engine`` names a class, and the source already matched."""
    if name == "*":
        return False
    if source.split(".")[0] != "sharpit":
        return "." not in source
    parent = SRC.joinpath(*source.split("."))
    # names, not ``is_file``: a case-insensitive disk would read ``Dialect`` as the module ``dialect.py``
    return parent.is_dir() and {name, f"{name}.py"} & {entry.name for entry in parent.iterdir()} != set()


def imports(path: Path, *, skip_type_checking: bool = False) -> tuple[str, ...]:
    """Absolute names of the modules ``path`` imports, relative imports resolved. Each file is parsed once per run."""
    return _imports(path, path.stat().st_mtime_ns, skip_type_checking=skip_type_checking)


@functools.cache
def _imports(path: Path, _mtime_ns: int, *, skip_type_checking: bool) -> tuple[str, ...]:
    module = _module_name(path)
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]

    def visit(node: ast.AST) -> Iterator[str]:
        if skip_type_checking and isinstance(node, ast.If) and getattr(node.test, "id", None) == "TYPE_CHECKING":
            for child in node.orelse:
                yield from visit(child)
            return
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
                source = f"{base}.{node.module}" if node.module else base
            else:
                source = node.module or ""
            if source:
                yield source
                # ``from X import a`` reaches ``X.a`` when ``a`` is a module: a name re-exported by ``X`` is not one
                yield from (f"{source}.{a.name}" for a in node.names if _names_a_module(source, a.name))
        for child in ast.iter_child_nodes(node):
            yield from visit(child)

    return tuple(visit(ast.parse(path.read_text(encoding="utf-8"))))


def _collector(module: str) -> str | None:
    parts = module.split(".")
    return parts[3] if parts[:3] == ["sharpit", "engine", "collectors"] and len(parts) > 3 else None


def framework_violations(root: Path = ENGINE) -> list[str]:
    return [
        f"{_rel(path)} imports {name}"
        for path in sorted(root.rglob("*.py"))
        for name in imports(path, skip_type_checking=True)
        if _within(name, FRAMEWORKS)
    ]


def adapter_violations(root: Path = ENGINE) -> list[str]:
    return [
        f"{_rel(path)} imports {name}"
        for path in sorted(root.rglob("*.py"))
        for name in imports(path)
        if _within(name, ADAPTERS)
    ]


def cli_inward_violations(root: Path | None = None) -> list[str]:
    package = root or SRC / "sharpit"
    return [
        f"{_rel(path)} imports {name}"
        for path in sorted(package.rglob("*.py"))
        if not _gatekeeper_allows(_rel(path), {"sharpit/cli"})
        for name in imports(path)
        if _within(name, ("sharpit.cli",))
    ]


def cli_dependency_violations(root: Path | None = None) -> list[str]:
    package = root or SRC / "sharpit"
    return [
        f"{_rel(path)} imports {name}"
        for path in sorted((package / "cli").rglob("*.py"))
        for name in imports(path)
        if not any(_within(name, (allowed,)) for allowed in CLI_STDLIB)
        and not _within(name, ("sharpit.cli",))
        and name != "sharpit"
        and not (
            _rel(path) == "sharpit/cli/client.py"
            and (
                any(
                    _within(name, (library,)) for library in GATEKEEPERS if library in ("urllib.request", "http.client")
                )
                or name in ("urllib", "http")
            )
        )
    ] + package_name_violations(package / "cli", source_name="CLI")


def cli_dynamic_loading_violations(root: Path | None = None) -> list[str]:
    package = root or SRC / "sharpit"
    found: list[str] = []
    for path in sorted((package / "cli").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases = _aliases(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Import)
                and any(alias.name == "importlib.util" for alias in node.names)
                or (
                    isinstance(node, ast.ImportFrom)
                    and (
                        node.module == "importlib"
                        and any(alias.name == "util" for alias in node.names)
                        or node.module is not None
                        and node.module.startswith("importlib.util")
                    )
                )
            ):
                found.append(f"{_rel(path)}:{node.lineno} uses importlib.util")
            if isinstance(node, ast.Call):
                call = _dotted(node.func, aliases)
                if call in (
                    "importlib.import_module",
                    "builtins.__import__",
                    "__import__",
                    "importlib.__import__",
                    "exec",
                    "eval",
                    "compile",
                    "builtins.exec",
                    "builtins.eval",
                    "builtins.compile",
                ):
                    found.append(f"{_rel(path)}:{node.lineno} calls {call}")
                elif call == "importlib.resources.files" and (
                    not node.args
                    or not isinstance(node.args[0], ast.Constant)
                    or not isinstance(node.args[0].value, str)
                ):
                    found.append(f"{_rel(path)}:{node.lineno} calls importlib.resources.files without a string literal")
            elif isinstance(node, ast.Attribute) and _dotted(node, aliases) == "importlib.util":
                found.append(f"{_rel(path)}:{node.lineno} uses importlib.util")
            elif isinstance(node, (ast.Attribute, ast.Subscript)) and _dotted(node.value, aliases) == "sys.modules":
                found.append(f"{_rel(path)}:{node.lineno} accesses sys.modules")
    return found


def cli_network_call_violations(root: Path | None = None) -> list[str]:
    package = root or SRC / "sharpit"
    found: list[str] = []
    for path in sorted((package / "cli").rglob("*.py")):
        if _rel(path) == "sharpit/cli/client.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases = _aliases(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                dotted = _dotted(node, aliases)
                if dotted and (
                    dotted.startswith("urllib.request.")
                    or dotted.startswith("http.client.")
                    or dotted.startswith("client.request.")
                    or dotted.startswith("client.http_client.")
                    or dotted.startswith("sharpit.cli.client.request.")
                    or dotted.startswith("sharpit.cli.client.http_client.")
                    or dotted.startswith("client._")
                    or dotted.startswith("sharpit.cli.client._")
                ):
                    found.append(f"{_rel(path)}:{node.lineno} uses {dotted}")
            if isinstance(node, ast.ImportFrom) and node.module == "sharpit.cli.client":
                source = (path.parent / "client.py").read_text(encoding="utf-8")
                match = re.search(r"__all__\s*=\s*\[([^\]]*)\]", source)
                public = set(ast.literal_eval("[" + match.group(1) + "]")) if match else set()
                found.extend(
                    f"{_rel(path)}:{node.lineno} imports non-public sharpit.cli.client.{alias.name}"
                    for alias in node.names
                    if alias.name not in public
                )
    return found


def collector_violations(root: Path = COLLECTORS) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        own = _collector(_module_name(path))
        for name in imports(path):
            other = _collector(name)
            if own and other and other != own:
                found.append(f"{_rel(path)} imports {name}: collector {own!r} reaches into {other!r}")
            elif (kind := _insight_kind(_module_name(path))) and (target := _insight_kind(name)) and target != kind:
                found.append(f"{_rel(path)} imports {name}: insight kind {kind!r} reaches into {target!r}")
    return found


def _insight_kind(module: str) -> str | None:
    """The Runtime Insights kind a module is (``engine/collectors/insights/kinds/<kind>``): rule 3 inside insights."""
    parts = module.split(".")
    return parts[5] if parts[:5] == [*_INSIGHT_KINDS] and len(parts) > 5 else None


_INSIGHT_KINDS = ("sharpit", "engine", "collectors", "insights", "kinds")


def _gatekeeper_allows(rel: str, allowed: set[str]) -> bool:
    """A gatekeeper entry is a file, or a package directory that covers every module below it."""
    return rel in allowed or any(rel.startswith(f"{entry}/") for entry in allowed)


def gatekeeper_violations(root: Path | None = None) -> list[str]:
    found: dict[
        tuple[str, str], str
    ] = {}  # one report per file and library: ``from sqlalchemy import event`` is two names
    for path in sorted((root or SRC / "sharpit").rglob("*.py")):
        for name in imports(path):
            for lib, allowed in GATEKEEPERS.items():
                if _within(name, (lib,)) and not _gatekeeper_allows(_rel(path), allowed):
                    found.setdefault(
                        (_rel(path), lib),
                        f"{_rel(path)} imports {name}: only {sorted(allowed) or 'no file'} may import {lib}",
                    )
    return list(found.values())


# the attributes of an ``ssl.SSLContext`` that decide what it accepts
_TLS_CHECKS = {
    "check_hostname",
    "hostname_checks_common_name",
    "maximum_version",
    "minimum_version",
    "verify_flags",
    "verify_mode",
}
_TLS_NAMES = re.compile("|".join(["ssl", "load_verify_locations", *sorted(_TLS_CHECKS)]))


def tls_violations(root: Path | None = None) -> list[str]:
    """What a syntax check sees of a use of ``ssl`` other than ``ssl.create_default_context()``: any other name of the
    module, also through ``http.client.ssl``; the module as a value (``getattr(ssl, ...)``, ``vars(ssl)``); an argument
    of the call; and on any object a write to a name in ``_TLS_CHECKS`` or a use of ``load_verify_locations``.

    It does not see a module fetched by name (``sys.modules``, ``importlib``), a write whose attribute name is computed
    or that goes through ``__dict__``, a context's ``options`` (too common a name) and its other methods
    (``load_default_certs``, ``set_ciphers``), or a change made outside this package. The transport's own tests cover
    the context it builds.
    """
    sources = {path: path.read_text(encoding="utf-8") for path in sorted((root or SRC / "sharpit").rglob("*.py"))}
    return [
        f"{_rel(path)} uses {used}"
        for path, source in sources.items()
        if _TLS_NAMES.search(source)  # parsing the whole package takes seconds
        for used in _tls_uses(ast.parse(source))
    ]


def _tls_uses(tree: ast.Module) -> list[str]:
    aliases = _aliases(tree)
    qualifiers = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    return [used for node in ast.walk(tree) if (used := _tls_use(node, aliases, id(node) in qualifiers)) is not None]


def _tls_use(node: ast.AST, aliases: dict[str, str], qualifier: bool) -> str | None:
    if isinstance(node, ast.ImportFrom) and node.module == "ssl":
        return next((f"ssl.{a.name}" for a in node.names if a.name != "create_default_context"), None)
    if isinstance(node, ast.Call):
        if _dotted(node.func, aliases) == "ssl.create_default_context" and (node.args or node.keywords):
            return "ssl.create_default_context with arguments"
        if isinstance(node.func, ast.Name) and node.func.id == "setattr" and len(node.args) > 1:
            name = node.args[1]
            return f"a write to {name.value}" if isinstance(name, ast.Constant) and name.value in _TLS_CHECKS else None
    if isinstance(node, ast.Attribute) and node.attr in _TLS_CHECKS and isinstance(node.ctx, ast.Store):
        return f"a write to {node.attr}"
    if isinstance(node, ast.Attribute) and node.attr == "load_verify_locations":
        return node.attr
    if isinstance(node, ast.Name | ast.Attribute) and not qualifier:
        _before, module, name = f".{_dotted(node, aliases) or ''}.".rpartition(".ssl.")
        if module and name != "create_default_context.":
            return f"ssl.{name.rstrip('.')}" if name else "ssl as a value"
    return None


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> dotted name, from imports and plain ``name = a.b`` assignments anywhere in the module."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update({(a.asname or a.name.split(".")[0]): (a.name if a.asname else a.name.split(".")[0])
                          for a in node.names})  # fmt: skip
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.update({(a.asname or a.name): f"{node.module}.{a.name}" for a in node.names})
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            dotted = _dotted(node.value, found)
            if dotted is not None:
                found[node.targets[0].id] = dotted
    return found


def _dotted(node: ast.expr, aliases: dict[str, str]) -> str | None:
    """``a.b.c`` with ``a`` resolved through ``aliases`` (an unknown root stays as written), else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
    ):
        base = _dotted(node.args[0], aliases)
        attr = node.args[1]
        suffix = ".".join(reversed(parts))
        return (
            ".".join(filter(None, (base, attr.value, suffix)))
            if base and isinstance(attr, ast.Constant) and isinstance(attr.value, str)
            else None
        )
    if not isinstance(node, ast.Name):
        return None
    chain = [node.id, *reversed(parts)]
    for index, part in enumerate(chain):
        if part in aliases:
            prefix = [] if index and chain[0] == "self" else chain[:index]
            return ".".join([*prefix, aliases[part], *chain[index + 1 :]])
    return ".".join(chain)


def _getattr_state_change(node: ast.Call, aliases: dict[str, str]) -> str | None:
    if not isinstance(node.func, ast.Name) or node.func.id != "getattr" or len(node.args) < 2:
        return None
    if not isinstance(node.args[1], ast.Constant) or not isinstance(node.args[1].value, str):
        return None
    if node.args[1].value in _MONITORING:
        return f"sys.monitoring.{node.args[1].value}"
    if node.args[1].value in ("monitoring", "addaudithook"):
        return f"sys.{node.args[1].value}"
    name = ".".join(filter(None, (_dotted(node.args[0], aliases), node.args[1].value)))
    return name if name in INTERPRETER_STATE_CALLS or name == "sys.monitoring" else None


def _state_target_changes(node: ast.AST, aliases: dict[str, str]) -> Iterator[tuple[int, str]]:
    targets = (
        list(node.targets)
        if isinstance(node, ast.Assign | ast.Delete)
        else [node.target]
        if isinstance(node, ast.AugAssign)
        else []
    )
    for target in targets:
        dotted = _dotted(target.value if isinstance(target, ast.Subscript) else target, aliases)
        if dotted in INTERPRETER_STATE_CALLS or (dotted and dotted.startswith(_PROCESS_STATE_PREFIXES)):
            yield node.lineno, dotted


def _state_changes(tree: ast.Module) -> Iterator[tuple[int, str]]:
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _getattr_state_change(node, aliases) or _dotted(node.func, aliases)
            fetches_monitoring = name == "sys.monitoring"  # getattr(x, "monitoring") hands out the namespace
            if (
                fetches_monitoring
                or name in INTERPRETER_STATE_CALLS
                or (name and name.startswith(_PROCESS_STATE_PREFIXES))
            ):
                yield node.lineno, name
        elif isinstance(node, ast.Attribute) and node.attr in (*_MONITORING, "addaudithook"):
            name = _dotted(node, aliases)
            yield (
                node.lineno,
                name
                if name in INTERPRETER_STATE_CALLS
                else ("sys.addaudithook" if node.attr == "addaudithook" else f"sys.monitoring.{node.attr}"),
            )
        else:
            yield from _state_target_changes(node, aliases)


def interpreter_state_violations(root: Path | None = None) -> list[str]:
    """Report state changes outside their session or runtime-state package allow-lists."""
    found: list[str] = []
    for path in sorted((root or SRC / "sharpit").rglob("*.py")):
        rel = _rel(path)
        for line, name in sorted(set(_state_changes(ast.parse(path.read_text(encoding="utf-8"))))):
            if rel == GC_PAUSE_SENSOR and name in _GC_PAUSE_CALLS:
                continue
            allowed = (
                RUNTIME_STATE_MODULES
                if name in _STRICT_RUNTIME_STATE_CALLS or name.startswith(_PROCESS_STATE_PREFIXES)
                else SESSION_MODULES
            )
            if not _gatekeeper_allows(rel, allowed):
                found.append(f"{rel}:{line} calls {name}")
    return found


def package_name_violations(root: Path = ENGINE, *, source_name: str = "engine") -> list[str]:
    """Imports of a ``sharpit`` package name other than ``__version__`` from a package boundary."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        package = _module_name(path) if path.name == "__init__.py" else _module_name(path).rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import) and any(alias.name == "sharpit" for alias in node.names):
                found.append(f"{_rel(path)} imports sharpit: the {source_name} may import only __version__")
            elif isinstance(node, ast.ImportFrom):
                source = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
                source = (f"{source}.{node.module}" if node.module else source) if node.level else node.module
                found += [
                    f"{_rel(path)} imports {alias.name} from sharpit: the {source_name} may import only __version__"
                    for alias in node.names
                    if source == "sharpit" and alias.name != "__version__"
                ]
    return found


def test_engine_modules_do_not_import_frameworks():
    assert framework_violations() == []


def test_console_engine_package_cannot_import_flask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    console = tmp_path / "src" / "sharpit" / "engine" / "console"
    console.mkdir(parents=True)
    (console / "console.py").write_text("import flask\n", encoding="utf-8")

    assert framework_violations(console.parent) == ["sharpit/engine/console/console.py imports flask"]


def test_engine_never_imports_an_adapter():
    assert adapter_violations() == []


def test_flask_import_is_confined_to_its_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src"
    adapter = source / "sharpit" / "flask"
    engine = source / "sharpit" / "engine"
    adapter.mkdir(parents=True)
    engine.mkdir(parents=True)
    (adapter / "__init__.py").write_text("import flask\n", encoding="utf-8")
    (adapter / "introspector.py").write_text("import flask\n", encoding="utf-8")
    (engine / "tools.py").write_text("import flask\nimport sharpit.flask.introspector\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert adapter_violations(engine) == ["sharpit/engine/tools.py imports sharpit.flask.introspector"]
    assert gatekeeper_violations() == ["sharpit/engine/tools.py imports flask: only ['sharpit/flask'] may import flask"]


def test_the_engine_imports_only_the_version_from_the_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    live = package_name_violations()
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    engine = tmp_path / "src" / "sharpit" / "engine"
    (engine / "collectors").mkdir(parents=True)
    (engine / "mcp.py").write_text("from sharpit import __version__\n", encoding="utf-8")
    (engine / "tools.py").write_text("from sharpit import __version__, install\nimport sharpit\n", encoding="utf-8")
    (engine / "collectors" / "x.py").write_text("from ... import install\n", encoding="utf-8")

    planted = package_name_violations(engine)

    assert live == []
    assert planted == [
        "sharpit/engine/collectors/x.py imports install from sharpit: the engine may import only __version__",
        "sharpit/engine/tools.py imports install from sharpit: the engine may import only __version__",
        "sharpit/engine/tools.py imports sharpit: the engine may import only __version__",
    ]


def test_collectors_never_import_each_other():
    assert collector_violations() == []


def test_optional_and_network_libraries_stay_behind_their_gatekeeper():
    assert gatekeeper_violations() == []


def test_pytest_gatekeeper_covers_the_plugin_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # replaces test_pytest_gatekeeper_allows_every_plugin_submodule (its helpers changed after its red commit)
    source = tmp_path / "src"
    plugin = source / "sharpit" / "pytest_plugin"
    engine = source / "sharpit" / "engine"
    plugin.mkdir(parents=True)
    engine.mkdir(parents=True)
    (plugin / "session.py").write_text("import pytest\n", encoding="utf-8")
    (plugin / "apps.py").write_text("import _pytest\n", encoding="utf-8")
    (engine / "rogue.py").write_text("import pytest\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    violations = gatekeeper_violations()

    assert violations == ["sharpit/engine/rogue.py imports pytest: only ['sharpit/pytest_plugin'] may import pytest"]


def test_opentelemetry_import_is_confined_to_engine_otel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # replaces test_opentelemetry_stays_behind_engine_otel_gatekeeper (its helpers changed after its red commit)
    source = tmp_path / "src"
    engine = source / "sharpit" / "engine"
    engine.mkdir(parents=True)
    (engine / "otel.py").write_text("import opentelemetry.trace\n", encoding="utf-8")
    (engine / "tools.py").write_text("import opentelemetry.trace\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    violations = gatekeeper_violations()

    assert violations == [
        "sharpit/engine/tools.py imports opentelemetry.trace: only ['sharpit/engine/otel.py'] may import opentelemetry"
    ]


def test_subprocess_import_is_confined_to_the_alembic_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collectors = tmp_path / "src" / "sharpit" / "engine" / "collectors"
    collectors.mkdir(parents=True)
    (collectors / "alembic_cli.py").write_text("import subprocess\n", encoding="utf-8")
    (collectors / "alembic.py").write_text("from subprocess import Popen\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert [v.split(": only")[0] for v in gatekeeper_violations()] == [
        "sharpit/engine/collectors/alembic.py imports subprocess"
    ]


def test_network_imports_are_confined_to_the_vulnerability_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vulns = tmp_path / "src" / "sharpit" / "engine" / "collectors" / "vulns"
    vulns.mkdir(parents=True)
    (vulns / "osv.py").write_text("import http.client\nimport urllib.request\n", encoding="utf-8")
    (vulns / "epss.py").write_text("import http.client\nimport urllib.request\n", encoding="utf-8")
    (vulns / "report.py").write_text("import urllib.request\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert [v.split(": only")[0] for v in gatekeeper_violations()] == [
        "sharpit/engine/collectors/vulns/epss.py imports http.client",
        "sharpit/engine/collectors/vulns/report.py imports urllib.request",
    ]


def test_the_credential_transport_is_the_only_other_network_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vulns = tmp_path / "src" / "sharpit" / "engine" / "collectors" / "vulns"
    vulns.mkdir(parents=True)
    planted = "import http.client\nimport ssl\nimport urllib.request\n"
    (vulns / "provider_transport.py").write_text(planted, encoding="utf-8")
    (vulns / "snyk.py").write_text(planted, encoding="utf-8")
    (vulns / "osv.py").write_text("import ssl\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert [v.split(": only")[0] for v in gatekeeper_violations()] == [
        "sharpit/engine/collectors/vulns/osv.py imports ssl",
        "sharpit/engine/collectors/vulns/snyk.py imports http.client",
        "sharpit/engine/collectors/vulns/snyk.py imports ssl",
        "sharpit/engine/collectors/vulns/snyk.py imports urllib.request",
    ]


def test_tls_checks_stay_on() -> None:
    assert tls_violations() == []


@pytest.mark.parametrize(
    ("code", "used"),
    [
        ("import ssl\nssl._create_unverified_context()\n", "ssl._create_unverified_context"),
        ("import ssl as tls\ntls.SSLContext()\n", "ssl.SSLContext"),
        ("from ssl import CERT_NONE\n", "ssl.CERT_NONE"),
        ("import ssl\nc = ssl.create_default_context()\nc.check_hostname = False\n", "a write to check_hostname"),
        ("import ssl\nc = ssl.create_default_context()\nc.verify_mode = 0\n", "a write to verify_mode"),
        (
            "import ssl\nc = ssl.create_default_context(cafile='x')\n",
            "ssl.create_default_context with arguments",
        ),
        ("import ssl\nc = ssl.create_default_context()\nc.verify_flags = 0\n", "a write to verify_flags"),
        ("import ssl\nc = ssl.create_default_context()\nc.verify_flags &= 0\n", "a write to verify_flags"),
        ("import ssl\nc = ssl.create_default_context()\nc.minimum_version = 0\n", "a write to minimum_version"),
        (
            "import ssl\nc = ssl.create_default_context()\nsetattr(c, 'check_hostname', False)\n",
            "a write to check_hostname",
        ),
        (
            "import ssl\nc = ssl.create_default_context()\nc.load_verify_locations('x')\n",
            "load_verify_locations",
        ),
        ("import http.client\nhttp.client.ssl._create_unverified_context()\n", "ssl._create_unverified_context"),
        ("from http.client import ssl\nssl.CERT_NONE\n", "ssl.CERT_NONE"),
        ("import ssl\ngetattr(ssl, '_create_unverified_context')()\n", "ssl as a value"),
        ("import ssl\nname = 'CERT_' + 'NONE'\ngetattr(ssl, name)\n", "ssl as a value"),
        ("import ssl\nvars(ssl)['CERT_NONE']\n", "ssl as a value"),
    ],
)
def test_switching_tls_checks_off_is_rejected(
    code: str, used: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "src" / "sharpit"
    package.mkdir(parents=True)
    (package / "leak.py").write_text(code, encoding="utf-8")
    (package / "fine.py").write_text("import ssl\nc = ssl.create_default_context()\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert tls_violations() == [f"sharpit/leak.py uses {used}"]


def test_only_the_cli_client_may_use_urllib_in_the_cli_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "src" / "sharpit" / "cli"
    cli.mkdir(parents=True)
    (cli / "client.py").write_text("import urllib.request\nimport http.client\n", encoding="utf-8")
    (cli / "other.py").write_text("import urllib.request\nimport http.client\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert [v.split(": only")[0] for v in gatekeeper_violations()] == [
        "sharpit/cli/other.py imports urllib.request",
        "sharpit/cli/other.py imports http.client",
    ]


def test_cli_import_boundaries_hold_on_the_real_tree() -> None:
    assert (SRC / "sharpit" / "cli").is_dir()
    assert cli_inward_violations() == []
    assert cli_dependency_violations() == []
    assert cli_network_call_violations() == []
    assert cli_dynamic_loading_violations() == []


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import urllib.request\nurllib.request.urlopen('x')", "urllib.request.urlopen"),
        ("from urllib import request\nrequest.urlopen('x')", "urllib.request.urlopen"),
        ("import http.client as hc\nhc.HTTPConnection('x')", "http.client.HTTPConnection"),
    ],
)
def test_cli_network_calls_are_confined_to_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: str
) -> None:
    root = tmp_path / "src" / "sharpit"
    (root / "cli").mkdir(parents=True)
    (root / "cli" / "rogue.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert cli_network_call_violations() == [f"sharpit/cli/rogue.py:2 uses {expected}"]


@pytest.mark.parametrize(
    "source",
    [
        "from sharpit.cli import client\nclient.request.urlopen('x')",
        "from sharpit.cli.client import _request\n_request.urlopen('x')",
        "from sharpit.cli import client\nclient._opener.open('x')",
    ],
)
def test_cli_client_reexports_and_private_members_are_not_accessible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    root = tmp_path / "src" / "sharpit"
    cli = root / "cli"
    cli.mkdir(parents=True)
    (cli / "client.py").write_text('__all__ = ["Client"]\n', encoding="utf-8")
    (cli / "rogue.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert cli_network_call_violations()


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import importlib\nimportlib.import_module('x')", "calls importlib.import_module"),
        ("__import__('x')", "calls __import__"),
        ("import sys\nsys.modules['x']", "accesses sys.modules"),
        ("import sys\nsys.modules.pop('x')", "accesses sys.modules"),
        ("import importlib\nimportlib.__import__('x')", "calls importlib.__import__"),
        ("import importlib.util", "uses importlib.util"),
        ("from importlib.util import find_spec", "uses importlib.util"),
        ("import importlib\nx = importlib.util", "uses importlib.util"),
        ("exec('pass')", "calls exec"),
        ("eval('1')", "calls eval"),
        ("compile('1', '<x>', 'eval')", "calls compile"),
        (
            "from importlib.resources import files\nfiles(name)",
            "calls importlib.resources.files without a string literal",
        ),
    ],
)
def test_cli_dynamic_loading_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: str
) -> None:
    root = tmp_path / "src" / "sharpit"
    (root / "cli").mkdir(parents=True)
    (root / "cli" / "rogue.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path / "src")

    assert [item.split(":", 1)[1].split(" ", 1)[1] for item in cli_dynamic_loading_violations()] == [expected]


def test_cli_dependency_allow_list_is_fixed_and_gatekeeps_transitive_network_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    cli = source / "sharpit" / "cli"
    cli.mkdir(parents=True)
    bad = (
        "http.cookiejar",
        "urllib.robotparser",
        "xmlrpc.client",
        "http.server",
        "socketserver",
        "ftplib",
        "asyncio",
        "webbrowser",
        "_socket",
        "_ssl",
        "telnetlib",
        "cgi",
        "nntplib",
        "urllib.error",  # binds ``urllib``: ``urllib.request`` exports HTTPError and URLError for the client
        "subprocess",  # gated libraries other than the client's two are refused here too
        "sqlalchemy",
        "io",
        "shutil",
        "textwrap",
    )
    (cli / "leak.py").write_text("\n".join(f"import {name}" for name in bad), encoding="utf-8")
    (cli / "client.py").write_text("import urllib.request\nimport http.client\n", encoding="utf-8")
    (cli / "allowed.py").write_text(
        "from __future__ import annotations\n"
        "import argparse, dataclasses, enum, json, os, re, sys, time, typing\n"
        "from collections.abc import Callable\n"
        "from importlib import metadata, resources\n"
        "import urllib.parse\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert [v.split(" imports ", 1)[1] for v in cli_dependency_violations()] == list(bad)
    assert [v.split(": only")[0] for v in gatekeeper_violations() if "_socket" in v or "_ssl" in v] == [
        "sharpit/cli/leak.py imports _socket",
        "sharpit/cli/leak.py imports _ssl",
    ]


def test_nothing_outside_the_cli_imports_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src"
    root = source / "sharpit"
    for package in ("engine", "fastapi", "pytest_plugin", "report"):
        folder = root / package
        folder.mkdir(parents=True)
        (folder / "x.py").write_text("import sharpit.cli\n", encoding="utf-8")
    (root / "__init__.py").write_text("import sharpit.cli\n", encoding="utf-8")
    (root / "cli").mkdir()
    (root / "cli" / "inside.py").write_text("import sharpit.cli.x\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert cli_inward_violations() == [
        "sharpit/__init__.py imports sharpit.cli",
        "sharpit/engine/x.py imports sharpit.cli",
        "sharpit/fastapi/x.py imports sharpit.cli",
        "sharpit/pytest_plugin/x.py imports sharpit.cli",
        "sharpit/report/x.py imports sharpit.cli",
    ]


def test_cli_inward_boundary_does_not_exempt_a_sibling_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src"
    root = source / "sharpit"
    (root / "cli_extra").mkdir(parents=True)
    (root / "cli_extra" / "x.py").write_text("import sharpit.cli\n", encoding="utf-8")
    (root / "engine").mkdir()
    (root / "engine" / "y.py").write_text("import sharpit.cli_extra\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert cli_inward_violations() == ["sharpit/cli_extra/x.py imports sharpit.cli"]


def test_cli_may_import_only_package_version_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src"
    cli = source / "sharpit" / "cli"
    cli.mkdir(parents=True)
    (cli / "version.py").write_text(
        "from sharpit import __version__\nfrom .. import __version__\nfrom sharpit import install\nimport sharpit\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert cli_dependency_violations() == [
        "sharpit/cli/version.py imports install from sharpit: the CLI may import only __version__",
        "sharpit/cli/version.py imports sharpit: the CLI may import only __version__",
    ]


def test_the_cli_imports_only_the_standard_library_and_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src"
    cli = source / "sharpit" / "cli"
    cli.mkdir(parents=True)
    (cli / "x.py").write_text(
        "from __future__ import annotations\n"
        "import fastapi\nimport starlette\nimport sharpit.fastapi\nimport sharpit.pytest_plugin\n"
        "import sharpit.ui\nimport sharpit.engine\n"
        "from sharpit import install\nfrom sharpit.report import summary\nfrom sharpit import settings\n"
        "import sharpit.settings_registry\nimport httpx\nimport requests\nimport packaging\n"
        "import sharpit.cli_extra\n"  # a sibling that only shares the prefix is outside the cli package
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import sharpit.engine\n"
        "import json\nimport urllib.parse\nfrom importlib import metadata\n"
        "import sharpit.cli.y\nfrom . import y\n",
        encoding="utf-8",
    )
    (cli / "y.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    assert cli_dependency_violations() == [
        "sharpit/cli/x.py imports fastapi",
        "sharpit/cli/x.py imports starlette",
        "sharpit/cli/x.py imports sharpit.fastapi",
        "sharpit/cli/x.py imports sharpit.pytest_plugin",
        "sharpit/cli/x.py imports sharpit.ui",
        "sharpit/cli/x.py imports sharpit.engine",
        "sharpit/cli/x.py imports sharpit.report",
        "sharpit/cli/x.py imports sharpit.settings_registry",
        "sharpit/cli/x.py imports httpx",
        "sharpit/cli/x.py imports requests",
        "sharpit/cli/x.py imports packaging",
        "sharpit/cli/x.py imports sharpit.cli_extra",
        "sharpit/cli/x.py imports sharpit.engine",
        "sharpit/cli/x.py imports install from sharpit: the CLI may import only __version__",
        "sharpit/cli/x.py imports settings from sharpit: the CLI may import only __version__",
    ]


def test_prometheus_client_import_is_confined_to_metrics_gatekeeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    engine = source / "sharpit" / "engine"
    collectors = engine / "collectors" / "metrics"
    collectors.mkdir(parents=True)
    (collectors / "prometheus.py").write_text("import prometheus_client\n", encoding="utf-8")
    (engine / "tools.py").write_text("import prometheus_client\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "SRC", source)

    violations = gatekeeper_violations()

    allowed = "only ['sharpit/engine/collectors/metrics/prometheus.py'] may import prometheus_client"
    assert violations == [f"sharpit/engine/tools.py imports prometheus_client: {allowed}"]


def test_the_rules_catch_a_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each rule fails on a planted import, so a green run means the boundaries hold, not that the scan saw nothing."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    engine = tmp_path / "src" / "sharpit" / "engine"
    (engine / "collectors" / "loggers").mkdir(parents=True)

    def plant(rel: str, code: str) -> None:
        (engine / rel).write_text(code, encoding="utf-8")

    plant("collectors/loggers/__init__.py", "from ..health import health_report\n")
    plant("collectors/beans.py", "from sharpit.engine.collectors.mappings import x\n")
    (engine / "collectors" / "insights" / "kinds").mkdir(parents=True)
    plant("collectors/insights/kinds/slow_flush.py", "")
    plant("collectors/insights/kinds/orm_auto_flush.py", "from . import slow_flush\n")
    plant("tools.py", "import starlette.requests\nfrom sharpit.fastapi.adapter import y\nimport urllib.request\n")
    (engine / "sqla").mkdir()
    plant("sqla/listeners.py", "import sqlalchemy.pool\n")

    assert framework_violations(engine) == ["sharpit/engine/tools.py imports starlette.requests"]
    assert adapter_violations(engine) == ["sharpit/engine/tools.py imports sharpit.fastapi.adapter"]
    assert [v.split(": ")[1] for v in collector_violations(engine / "collectors")] == [
        "collector 'beans' reaches into 'mappings'",
        "insight kind 'orm_auto_flush' reaches into 'slow_flush'",
        "collector 'loggers' reaches into 'health'",
    ]
    assert [v.split(":")[0] for v in gatekeeper_violations(engine)] == [
        "sharpit/engine/tools.py imports urllib.request"
    ]


def test_insight_kind_may_not_import_another_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W5c: one module per Runtime Insights kind. The registry and a kind may use the shared insights modules; a kind
    never imports another kind, in any import form."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    insights = tmp_path / "src" / "sharpit" / "engine" / "collectors" / "insights"
    (insights / "kinds").mkdir(parents=True)
    files = {
        "__init__.py": "",
        "snapshot.py": "",
        "registry.py": "from .kinds import slow_flush, orm_auto_flush\n",
        "kinds/__init__.py": "",
        "kinds/slow_flush.py": "from ..snapshot import x\n",
        "kinds/orm_auto_flush.py": "from sharpit.engine.collectors.insights.kinds.slow_flush import y\n",
        "kinds/heap_growth_after_gc.py": "import sharpit.engine.collectors.insights.kinds.slow_flush\n",
    }
    for rel, code in files.items():
        (insights / rel).write_text(code, encoding="utf-8")

    assert collector_violations(insights.parent) == [
        "sharpit/engine/collectors/insights/kinds/heap_growth_after_gc.py imports"
        " sharpit.engine.collectors.insights.kinds.slow_flush: insight kind 'heap_growth_after_gc' reaches into"
        " 'slow_flush'",
        "sharpit/engine/collectors/insights/kinds/orm_auto_flush.py imports"
        " sharpit.engine.collectors.insights.kinds.slow_flush: insight kind 'orm_auto_flush' reaches into 'slow_flush'",
    ]


STATE_PROBE = """import gc
import sys
import tracemalloc as tm
from sys import settrace
tm.start()
gc.callbacks.append(print)
gc.callbacks[:] = []
settrace(None)
mon = sys.monitoring
mon.use_tool_id(4, "x")
gc.get_objects()
gc.get_referrers(gc)
"""


def test_interpreter_state_call_sites_only_in_session_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Planted state changes outside the session modules are reported; heap walks and session modules are not."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    engine = tmp_path / "src" / "sharpit" / "engine"
    plugin = tmp_path / "src" / "sharpit" / "pytest_plugin"
    for folder in (engine / "collectors", engine / "testsession", plugin):
        folder.mkdir(parents=True)
    (engine / "collectors" / "probe.py").write_text(STATE_PROBE, encoding="utf-8")
    (engine / "testsession" / "memory.py").write_text("import tracemalloc\ntracemalloc.start()\n", encoding="utf-8")

    planted = interpreter_state_violations()
    monkeypatch.undo()
    real = interpreter_state_violations()

    assert planted == [
        "sharpit/engine/collectors/probe.py:5 calls tracemalloc.start",
        "sharpit/engine/collectors/probe.py:6 calls gc.callbacks.append",
        "sharpit/engine/collectors/probe.py:7 calls gc.callbacks",
        "sharpit/engine/collectors/probe.py:8 calls sys.settrace",
        "sharpit/engine/collectors/probe.py:10 calls sys.monitoring.use_tool_id",
    ]
    assert real == []


def _planted_sensor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str) -> list[str]:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    sensors = tmp_path / "src" / "sharpit" / "engine" / "sensors"
    sensors.mkdir(parents=True)
    (sensors / name).write_text(source, encoding="utf-8")
    return interpreter_state_violations()


def test_the_pause_sensor_may_append_and_remove_its_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "import gc\ngc.callbacks.append(print)\ngc.callbacks.remove(print)\n"
    assert _planted_sensor(tmp_path, monkeypatch, "gc_pauses.py", source) == []


@pytest.mark.parametrize("name", ["lane.py", "gc_pauses_more.py"])
def test_a_sibling_of_the_pause_sensor_may_not_register_a_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source = "import gc\ngc.callbacks.append(print)\ngc.callbacks.remove(print)\n"
    assert _planted_sensor(tmp_path, monkeypatch, name, source) == [
        f"sharpit/engine/sensors/{name}:2 calls gc.callbacks.append",
        f"sharpit/engine/sensors/{name}:3 calls gc.callbacks.remove",
    ]


@pytest.mark.parametrize(
    ("change", "reported"),
    [
        ("gc.callbacks.clear()", "gc.callbacks.clear"),
        ("gc.callbacks.insert(0, print)", "gc.callbacks.insert"),
        ("gc.callbacks[:] = []", "gc.callbacks"),
        ("gc.callbacks = []", "gc.callbacks"),
        ("del gc.callbacks[0]", "gc.callbacks"),
        ("gc.disable()", "gc.disable"),
        ("gc.freeze()", "gc.freeze"),
        ("gc.set_threshold(0)", "gc.set_threshold"),
    ],
)
def test_the_pause_sensor_changes_nothing_else_of_the_collector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, reported: str
) -> None:
    assert _planted_sensor(tmp_path, monkeypatch, "gc_pauses.py", f"import gc\n{change}\n") == [
        f"sharpit/engine/sensors/gc_pauses.py:2 calls {reported}"
    ]


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import sys\nsys.addaudithook(print)\n", "sys.addaudithook"),
        ('import sys\nsys.monitoring.use_tool_id(1, "x")\n', "sys.monitoring.use_tool_id"),
        ("import sys\nsys.monitoring.set_events(1, 0)\n", "sys.monitoring.set_events"),
        ('import sys\nsys.monitoring.register_callback(1, "LINE", None)\n', "sys.monitoring.register_callback"),
        ("import sys\nsys.monitoring.free_tool_id(1)\n", "sys.monitoring.free_tool_id"),
        ("import sys\nsys.monitoring.restart_events()\n", "sys.monitoring.restart_events"),
        ("import sys\nsys.monitoring.set_local_events(1, object, 0)\n", "sys.monitoring.set_local_events"),
        ('import sys\ngetattr(sys, "addaudithook")(print)\n', "sys.addaudithook"),
        ('import sys\ngetattr(sys.monitoring, "set_events")(1, 0)\n', "sys.monitoring.set_events"),
        ('import os\nos.system("true")\n', "os.system"),
        ('import os\nos.spawnv(0, "x", [])\n', "os.spawnv"),
        ('import os\nos.execv("x", [])\n', "os.execv"),
    ],
)
def test_runtime_state_calls_outside_sensors_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: str
) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    engine = tmp_path / "src" / "sharpit" / "engine"
    (engine / "rogue.py").parent.mkdir(parents=True)
    (engine / "rogue.py").write_text(source, encoding="utf-8")

    violations = interpreter_state_violations()

    assert any("rogue.py" in violation and expected in violation for violation in violations)


def test_runtime_state_calls_inside_sensors_are_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    sensors = tmp_path / "src" / "sharpit" / "engine" / "sensors"
    sensors.mkdir(parents=True)
    (sensors / "audit.py").write_text("import sys\nsys.addaudithook(print)\n", encoding="utf-8")

    assert interpreter_state_violations() == []


def test_swallowed_plugin_module_has_no_runtime_state_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # W6 S1 moved swallowed.py's sys.monitoring use behind engine/sensors: only the sensors package may call it now
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    plugin = tmp_path / "src" / "sharpit" / "pytest_plugin"
    plugin.mkdir(parents=True)
    (plugin / "swallowed.py").write_text("import sys\nsys.monitoring.use_tool_id(3, 'sharpit')\n", encoding="utf-8")

    assert interpreter_state_violations() == ["sharpit/pytest_plugin/swallowed.py:2 calls sys.monitoring.use_tool_id"]


@pytest.mark.parametrize(
    "source",
    [
        "import sys\nclass Holder:\n    monitoring = sys.monitoring\n"
        "    def change(self):\n        self.monitoring.set_events(1, 0)\n",
        'import sys\nm = getattr(sys, "monitoring")\nm.set_events(1, 0)\n',
        'import sys\ngetattr(sys, "monitoring").set_events(1, 0)\n',
    ],
)
def test_runtime_state_attribute_shapes_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    rogue = tmp_path / "src" / "sharpit" / "engine" / "rogue.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(source, encoding="utf-8")

    assert any("rogue.py" in item and "sys.monitoring.set_events" in item for item in interpreter_state_violations())


@pytest.mark.parametrize("name", ["monitoring", "addaudithook"])
def test_runtime_state_getattr_names_are_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    rogue = tmp_path / "src" / "sharpit" / "engine" / "rogue.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(f"value = getattr(holder, {name!r})\n", encoding="utf-8")

    assert any(f"calls sys.{name}" in item for item in interpreter_state_violations())


def test_strict_runtime_calls_are_rejected_outside_sensors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    for rel in ("sharpit/pytest_plugin/other.py", "sharpit/engine/testsession/other.py"):
        path = tmp_path / "src" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("import sys\nsys.monitoring.use_tool_id(1, 'x')\n", encoding="utf-8")

    assert len(interpreter_state_violations()) == 2


def test_side_effect_guard_blocks_audit_hook_install(no_side_effects) -> None:
    source = Path(__file__).resolve().parents[2] / "src" / "sharpit" / "probe.py"
    code = compile("import sys\nsys.addaudithook()", str(source), "exec")
    with pytest.raises(TypeError):  # the spy calls the original: a bad call installs nothing that outlives the test
        exec(code)
    with pytest.raises(AssertionError, match="sys.addaudithook"):
        no_side_effects.verify()
    no_side_effects.rebaseline()


def test_side_effect_guard_blocks_monitoring_event_set(no_side_effects) -> None:
    import sys

    monitoring = sys.monitoring
    tool = next(tool for tool in range(6) if monitoring.get_tool(tool) is None)
    monitoring.use_tool_id(tool, "sharpit-test")
    try:
        source = Path(__file__).resolve().parents[2] / "src" / "sharpit" / "probe.py"
        exec(compile(f"import sys\nsys.monitoring.set_events({tool}, 0)", str(source), "exec"))
    finally:
        monitoring.free_tool_id(tool)
    with pytest.raises(AssertionError, match="sys.monitoring.set_events"):
        no_side_effects.verify()
    no_side_effects.rebaseline()


@pytest.mark.parametrize(
    "method, arguments", [("register_callback", "5, 'LINE', None"), ("restart_events", "5")]
)  # coverage owns id 1
def test_side_effect_guard_records_additional_monitoring_calls_after_network_unblock(
    no_side_effects, method: str, arguments: str
) -> None:
    no_side_effects.unblock_network()
    source = Path(__file__).resolve().parents[2] / "src" / "sharpit" / "probe.py"
    code = compile(f"import sys\nsys.monitoring.{method}({arguments})", str(source), "exec")
    with pytest.raises(TypeError):  # the spy calls the original: bad arguments change nothing
        exec(code)

    with pytest.raises(AssertionError, match=f"sys.monitoring.{method}"):
        no_side_effects.verify()
    no_side_effects.rebaseline()


def test_sysmon_coverage_child_does_not_crash(no_side_effects) -> None:
    """The subprocess test below runs this fixture while coverage owns a sys.monitoring tool id."""


def test_side_effect_guard_is_compatible_with_sysmon_coverage(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["COVERAGE_CORE"] = "sysmon"
    env["COVERAGE_FILE"] = str(tmp_path / ".coverage")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "--cov=src/sharpit",
            "--cov-report=",  # the run is the check: a report parses every module of the package
            "tests/engine/test_import_boundary.py::test_sysmon_coverage_child_does_not_crash",
        ],
        capture_output=True,
        check=False,
        env=env,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_sqla_package_is_the_only_sqlalchemy_importer() -> None:
    """0.5.0 spec §4.1: every module that imports SQLAlchemy lives in the ``engine/sqla/`` package."""
    importers = [
        _rel(path)
        for path in sorted((SRC / "sharpit").rglob("*.py"))
        if any(_within(n, ("sqlalchemy",)) for n in imports(path))
    ]
    outside = [rel for rel in importers if not rel.startswith("sharpit/engine/sqla/")]

    assert importers, "no module imports sqlalchemy: the scan proves nothing"
    assert outside == []


def test_planted_sqlalchemy_import_outside_package_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``sqla/`` gatekeeper allows every module of the package and nothing beside it, ``sqla_extra.py`` included."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    engine = tmp_path / "src" / "sharpit" / "engine"
    (engine / "sqla").mkdir(parents=True)
    (engine / "sqla" / "__init__.py").write_text("import sqlalchemy\n", encoding="utf-8")
    (engine / "sqla" / "listeners.py").write_text("from sqlalchemy import event\n", encoding="utf-8")
    (engine / "sqla_extra.py").write_text("import sqlalchemy.orm\n", encoding="utf-8")
    (engine / "models.py").write_text("from sqlalchemy.engine import Engine\n", encoding="utf-8")

    violations = [v.split(":")[0] for v in gatekeeper_violations()]

    assert violations == [
        "sharpit/engine/models.py imports sqlalchemy.engine",
        "sharpit/engine/sqla_extra.py imports sqlalchemy.orm",
    ]


def test_scheduler_libraries_stay_behind_their_gatekeepers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W5b lane C: APScheduler, Celery and arq each have one gatekeeper module under ``collectors/scheduled/``."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    scheduled = tmp_path / "src" / "sharpit" / "engine" / "collectors" / "scheduled"
    scheduled.mkdir(parents=True)
    for lib in ("apscheduler", "arq", "celery"):
        (scheduled / f"{lib}.py").write_text(f"import {lib}\n", encoding="utf-8")
    (scheduled / "__init__.py").write_text(
        "import apscheduler.job\nimport celery.schedules\nimport arq.cron\n", "utf-8"
    )

    violations = [v.split(":")[0] for v in gatekeeper_violations()]

    assert violations == [
        "sharpit/engine/collectors/scheduled/__init__.py imports apscheduler.job",
        "sharpit/engine/collectors/scheduled/__init__.py imports celery.schedules",
        "sharpit/engine/collectors/scheduled/__init__.py imports arq.cron",
    ]


def test_planted_cipher_library_import_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The security checks watch a cipher library through ``sys.modules``; no module of sharpit imports one."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    sinks = tmp_path / "src" / "sharpit" / "engine" / "sensors" / "sinks"
    sinks.mkdir(parents=True)
    (sinks / "libraries.py").write_text(
        "import cryptography\nfrom Crypto.Cipher import DES\nimport Cryptodome.Cipher.AES\n", encoding="utf-8"
    )

    violations = [v.split(":")[0] for v in gatekeeper_violations()]

    assert violations == [
        "sharpit/engine/sensors/sinks/libraries.py imports cryptography",
        "sharpit/engine/sensors/sinks/libraries.py imports Crypto.Cipher",
        "sharpit/engine/sensors/sinks/libraries.py imports Cryptodome.Cipher.AES",
    ]


def test_mail_libraries_stay_behind_their_gatekeepers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W7 lane E: smtplib and aiosmtplib are confined to engine/capture/mail.py."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    pkg = tmp_path / "src" / "sharpit" / "engine"
    pkg.mkdir(parents=True)
    (pkg / "leak.py").write_text("import smtplib\nimport aiosmtplib\n", encoding="utf-8")

    violations = [v.split(":")[0] for v in gatekeeper_violations()]

    assert violations == [
        "sharpit/engine/leak.py imports smtplib",
        "sharpit/engine/leak.py imports aiosmtplib",
    ]


def test_http_clients_stay_behind_their_gatekeeper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx, requests, urllib3 and aiohttp are the host's: no module imports them, engine/capture/outbound.py, which
    wraps their methods, included."""
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    pkg = tmp_path / "src" / "sharpit" / "engine"
    (pkg / "capture").mkdir(parents=True)
    libraries = ("httpx", "requests", "urllib3", "aiohttp")
    text = "".join(f"import {library}\n" for library in libraries)
    (pkg / "leak.py").write_text(text, encoding="utf-8")
    (pkg / "capture" / "outbound.py").write_text(text, encoding="utf-8")

    violations = [v.split(":")[0] for v in gatekeeper_violations()]

    assert violations == [
        f"sharpit/engine/{module}.py imports {library}"
        for module in ("capture/outbound", "leak")
        for library in libraries
    ]


def test_the_rules_name_every_method_the_outbound_capture_replaces() -> None:
    from sharpit.engine.capture import outbound

    rules = (SRC.parent / "AGENTS.md").read_text(encoding="utf-8")
    replaced = [*(client.key for client in outbound._CLIENTS), ".".join(outbound._HEAD)]
    assert [name for name in replaced if f"`{name}`" not in rules] == []


# 0.5.0 SQL output architecture, section 10 step 3: the ``sqltext`` package and its boundary.
SQLTEXT = "sharpit.engine.sqltext"
SQLTEXT_ADAPTERS = (
    "sharpit.engine.sqla",
    "sharpit.engine.otel",
    "sharpit.engine.sources",
    "sharpit.engine.capture",
    "sharpit.engine.context",
)


def _sqltext_files(root: Path | None = None) -> list[Path]:
    return sorted(((root or SRC / "sharpit") / "engine" / "sqltext").rglob("*.py"))


def sqltext_internal_violations(root: Path | None = None) -> list[str]:
    inside = {_rel(p) for p in _sqltext_files(root)}
    return [
        f"{_rel(path)} imports {name}"
        for path in sorted((root or SRC / "sharpit").rglob("*.py"))
        if _rel(path) not in inside
        for name in imports(path)
        if name.startswith(f"{SQLTEXT}.")
    ]


def sqltext_adapter_violations(root: Path | None = None) -> list[str]:
    return [
        f"{_rel(path)} imports {name}"
        for path in _sqltext_files(root)
        for name in imports(path)
        if _within(name, (*ADAPTERS, *SQLTEXT_ADAPTERS))
    ]


def sqltext_masking_violations(root: Path | None = None) -> list[str]:
    return [
        f"{_rel(path)} imports {name}"
        for path in _sqltext_files(root)
        if path.stem in ("family", "lexer", "render")
        for name in imports(path)
        if _within(name, ("sharpit.engine.masking",))
    ]


def sqltext_errors_private_violations(root: Path | None = None) -> list[str]:
    errors = (root or SRC / "sharpit") / "engine" / "sqltext" / "errors.py"
    if not errors.exists():
        return []
    tree = ast.parse(errors.read_text(encoding="utf-8"))
    return [
        f"{_rel(errors)} imports private lexer name {alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("sqltext.lexer")
        for alias in node.names
        if alias.name.startswith("_")
    ]


def _plant_sqltext(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> Path:
    monkeypatch.setitem(globals(), "SRC", tmp_path / "src")
    root = tmp_path / "src" / "sharpit"
    for rel, code in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(code, encoding="utf-8")
    return root


def test_sqltext_internals_stay_inside() -> None:
    assert sqltext_internal_violations() == []


def test_planted_sqltext_internal_import_outside_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plant_sqltext(
        tmp_path,
        monkeypatch,
        {
            "engine/sqltext/__init__.py": "from sharpit.engine.sqltext.dialect import Dialect\n",
            "engine/sqltext/dialect.py": "",
            "engine/masking.py": "from sharpit.engine.sqltext import MASK\n",
            "engine/tools.py": "from sharpit.engine.sqltext.lexer import t\nfrom sharpit.engine.sqltext import D\n",
        },
    )

    assert sqltext_internal_violations(root) == ["sharpit/engine/tools.py imports sharpit.engine.sqltext.lexer"]


def test_sqltext_imports_no_adapter() -> None:
    assert sqltext_adapter_violations() == []


def test_planted_sqltext_adapter_import_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plant_sqltext(
        tmp_path,
        monkeypatch,
        {
            "engine/sqltext/dialect.py": "from sharpit.engine.sqla import x\n",
            "engine/sqltext/family.py": "from sharpit.fastapi import x\n",
            "engine/sqltext/lexer.py": "from sharpit.engine.capture.statement import y\nimport re\n",
            "engine/sqltext/render.py": "from sharpit.fastapi import z\n",
            "engine/sqltext/constants.py": "from sharpit.engine.sqltext.dialect import Dialect\n",
        },
    )

    assert sqltext_adapter_violations(root) == [
        "sharpit/engine/sqltext/dialect.py imports sharpit.engine.sqla",
        "sharpit/engine/sqltext/family.py imports sharpit.fastapi",
        "sharpit/engine/sqltext/lexer.py imports sharpit.engine.capture.statement",
        "sharpit/engine/sqltext/render.py imports sharpit.fastapi",
    ]


def test_sqltext_readers_and_render_import_no_masking() -> None:
    assert sqltext_masking_violations() == []


def test_planted_masking_import_in_lexer_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plant_sqltext(
        tmp_path,
        monkeypatch,
        {
            "engine/sqltext/lexer.py": "from sharpit.engine.masking import mask\n",
            "engine/sqltext/family.py": "from sharpit.engine.masking import mask\n",
            "engine/sqltext/render.py": "import sharpit.engine.masking\n",
            "engine/sqltext/dialect.py": "from sharpit.engine.masking import mask\n",
        },
    )

    assert sqltext_masking_violations(root) == [
        "sharpit/engine/sqltext/family.py imports sharpit.engine.masking",
        "sharpit/engine/sqltext/lexer.py imports sharpit.engine.masking",
        "sharpit/engine/sqltext/render.py imports sharpit.engine.masking",
    ]


def test_sqltext_names_no_optional_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = gatekeeper_violations()
    root = _plant_sqltext(tmp_path, monkeypatch, {"engine/sqltext/errors.py": "import sqlalchemy\n"})

    planted = gatekeeper_violations(root)

    assert [v for v in real if "engine/sqltext/" in v] == []
    assert planted == [
        "sharpit/engine/sqltext/errors.py imports sqlalchemy: only ['sharpit/engine/sqla'] may import sqlalchemy"
    ]


def test_errors_imports_no_lexer_private() -> None:
    assert sqltext_errors_private_violations() == []


def test_a_planted_error_import_of_a_lexer_private_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plant_sqltext(
        tmp_path,
        monkeypatch,
        {"engine/sqltext/errors.py": "from sharpit.engine.sqltext.lexer import _scan\n"},
    )

    assert sqltext_errors_private_violations(root) == [
        "sharpit/engine/sqltext/errors.py imports private lexer name _scan"
    ]


# A ``from X import a`` form names ``X.a`` when ``a`` is a submodule: every rule has to see it (review of Tasks 9, 10).
FROM_FORM_PLANTS: dict[str, tuple[dict[str, str], Callable[[Path], list[str]], list[str]]] = {
    "sqltext_submodule_from_outside": (
        {"engine/sqltext/lexer.py": "", "engine/tools.py": "from sharpit.engine.sqltext import lexer\n"},
        sqltext_internal_violations,
        ["sharpit/engine/tools.py imports sharpit.engine.sqltext.lexer"],
    ),
    "sqltext_submodule_relative_from_outside": (
        {"engine/sqltext/lexer.py": "", "engine/tools.py": "from .sqltext import lexer\n"},
        sqltext_internal_violations,
        ["sharpit/engine/tools.py imports sharpit.engine.sqltext.lexer"],
    ),
    "sqltext_root_name_is_not_a_submodule": (
        {"engine/sqltext/__init__.py": "", "engine/tools.py": "from sharpit.engine.sqltext import Dialect, MASK\n"},
        sqltext_internal_violations,
        [],
    ),
    "sqla_and_otel_in_sqltext": (
        {
            "engine/sqla/__init__.py": "",
            "engine/otel.py": "",
            "engine/sqltext/dialect.py": "from sharpit.engine import sqla\nfrom sharpit.engine import otel\n",
        },
        sqltext_adapter_violations,
        [
            "sharpit/engine/sqltext/dialect.py imports sharpit.engine.sqla",
            "sharpit/engine/sqltext/dialect.py imports sharpit.engine.otel",
        ],
    ),
    "adapter_package_from_sharpit": (
        {"fastapi/__init__.py": "", "engine/tools.py": "from sharpit import fastapi\n"},
        lambda root: adapter_violations(root / "engine"),
        ["sharpit/engine/tools.py imports sharpit.fastapi"],
    ),
    "cli_from_sharpit": (
        {"cli/__init__.py": "", "fastapi/x.py": "from sharpit import cli\n"},
        cli_inward_violations,
        ["sharpit/fastapi/x.py imports sharpit.cli"],
    ),
    "masking_in_lexer_from_engine": (
        {"engine/masking.py": "", "engine/sqltext/lexer.py": "from sharpit.engine import masking\n"},
        sqltext_masking_violations,
        ["sharpit/engine/sqltext/lexer.py imports sharpit.engine.masking"],
    ),
    "masking_in_render_relative_parent": (
        {"engine/masking.py": "", "engine/sqltext/render.py": "from .. import masking\n"},
        sqltext_masking_violations,
        ["sharpit/engine/sqltext/render.py imports sharpit.engine.masking"],
    ),
    "collector_reaches_a_sibling": (
        {
            "engine/collectors/mappings.py": "",
            "engine/collectors/beans.py": "from sharpit.engine.collectors import mappings\n",
        },
        lambda root: collector_violations(root / "engine" / "collectors"),
        [
            "sharpit/engine/collectors/beans.py imports sharpit.engine.collectors.mappings:"
            " collector 'beans' reaches into 'mappings'"
        ],
    ),
    "collector_reaches_a_sibling_relative": (
        {"engine/collectors/mappings.py": "", "engine/collectors/beans.py": "from . import mappings\n"},
        lambda root: collector_violations(root / "engine" / "collectors"),
        [
            "sharpit/engine/collectors/beans.py imports sharpit.engine.collectors.mappings:"
            " collector 'beans' reaches into 'mappings'"
        ],
    ),
    "network_client_from_urllib": (
        {"engine/tools.py": "from urllib import request\n"},
        lambda root: [v.split(": only")[0] for v in gatekeeper_violations(root)],
        ["sharpit/engine/tools.py imports urllib.request"],
    ),
}


@pytest.mark.parametrize("plant", FROM_FORM_PLANTS)
def test_a_from_import_of_a_submodule_is_seen(plant: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files, check, wanted = FROM_FORM_PLANTS[plant]
    root = _plant_sqltext(tmp_path, monkeypatch, files)

    assert check(root) == wanted
