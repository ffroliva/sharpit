"""Tests for the application import graph and cycle detection (spec §5.5)."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Self

from sharpit.engine import appsource
from sharpit.engine.appsource import ModuleInfo, SourceIndex
from sharpit.engine.collectors.architecture.graph import build_graph


def _write(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_cycle_detected_with_members(tmp_path: Path) -> None:
    pkg = tmp_path / "cycl_app"
    _write(pkg / "__init__.py")
    _write(pkg / "a.py", "import cycl_app.b\n")
    _write(pkg / "b.py", "import cycl_app.a\n")

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index)
    cycles = graph.find_cycles()

    assert len(cycles) == 1
    assert set(cycles[0].members) == {"cycl_app.a", "cycl_app.b"}


def test_relative_imports_resolved(tmp_path: Path) -> None:
    pkg = tmp_path / "rel_app"
    _write(pkg / "__init__.py")
    _write(pkg / "common.py", "VAL = 1\n")
    _write(pkg / "sub" / "__init__.py")
    _write(pkg / "sub" / "b.py", "B = 2\n")
    _write(
        pkg / "sub" / "a.py",
        "from . import b\nfrom ..common import VAL\n",
    )

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index)
    targets = [e.target for e in graph.edges.get("rel_app.sub.a", [])]

    assert "rel_app.sub.b" in targets
    assert "rel_app.common" in targets


def test_type_checking_imports_excluded(tmp_path: Path) -> None:
    pkg = tmp_path / "tc_app"
    _write(pkg / "__init__.py")
    _write(pkg / "runtime.py", "R = 1\n")
    _write(pkg / "types_only.py", "T = 2\n")
    _write(
        pkg / "consumer.py",
        "import tc_app.runtime\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import tc_app.types_only\n",
    )

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index)
    targets = [e.target for e in graph.edges.get("tc_app.consumer", [])]

    assert targets == ["tc_app.runtime"]


def test_conditional_import_is_an_edge(tmp_path: Path) -> None:
    pkg = tmp_path / "cond_app"
    _write(pkg / "__init__.py")
    _write(pkg / "target.py", "T = 1\n")
    _write(
        pkg / "consumer.py",
        "import sys\nif sys.platform == 'win32':\n    import cond_app.target\n",
    )

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index)
    targets = [e.target for e in graph.edges.get("cond_app.consumer", [])]

    assert "cond_app.target" in targets


def test_external_imports_ignored(tmp_path: Path) -> None:
    pkg = tmp_path / "ext_app"
    _write(pkg / "__init__.py")
    _write(pkg / "internal.py", "I = 1\n")
    _write(
        pkg / "consumer.py",
        "import os\nimport sys\nimport fastapi\nimport ext_app.internal\n",
    )

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index)
    targets = [e.target for e in graph.edges.get("ext_app.consumer", [])]

    assert targets == ["ext_app.internal"]


def test_deep_import_chain_does_not_crash() -> None:
    # an import chain deeper than the interpreter's recursion limit (bound: 2,000 files), closed into one cycle
    from sharpit.engine.collectors.architecture.graph import ImportEdge, ImportGraph  # noqa: PLC0415

    names = [f"deep_app.m{i:04d}" for i in range(3000)]
    graph = ImportGraph()
    graph.nodes.update(names)
    for i, name in enumerate(names):
        graph.edges[name] = [ImportEdge(name, names[(i + 1) % len(names)], 1, Path("m.py"))]

    try:
        cycles = graph.find_cycles()
    except RecursionError:
        cycles = []

    assert [len(c.members) for c in cycles] == [3000]


def test_production_import_of_test_module_keeps_unresolved_edge(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "__init__.py")
    _write(pkg / "core.py", "from app.tests import helper\nimport app.two.internal.test_fixture\n")
    _write(pkg / "tests" / "helper.py", "X = 1\n")
    _write(pkg / "two" / "internal" / "test_fixture.py", "Y = 2\n")

    index = appsource.build_index(pkg, thread=False)
    graph = build_graph(index, "app")
    targets = [e.target for e in graph.edges.get("app.core", [])]

    assert "app.tests.helper" not in index.modules
    assert "app.two.internal.test_fixture" not in index.modules
    assert "app.two.internal.test_fixture" in targets
    assert any(t == "app.tests" or t.startswith("app.tests.") for t in targets)


def test_unresolved_test_module_import_is_not_collapsed_to_parent_package() -> None:
    core_src = "from app.tests import helper\nfrom app import test_helper\nimport app.two.internal.test_fixture\n"
    index = SourceIndex(
        modules={
            "app": ModuleInfo("app", Path("app/__init__.py"), ast.parse(""), (), ()),
            "app.core": ModuleInfo(
                "app.core",
                Path("app/core.py"),
                ast.parse(core_src),
                ("app.tests", "app", "app.two.internal.test_fixture"),
                (),
            ),
        },
        excluded_tests=frozenset({"app.tests", "app.test_helper", "app.two.internal.test_fixture"}),
    )

    graph = build_graph(index, "app")
    targets = [e.target for e in graph.edges.get("app.core", [])]

    assert "app.two.internal.test_fixture" in targets
    assert "app.test_helper" in targets
    assert any(t == "app.tests" or t.startswith("app.tests.") for t in targets)


def test_from_imported_function_resolves_to_longest_known_module(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "a.py", "from app.b import test_connection\n")
    _write(pkg / "b.py", "from app.a import x\ndef test_connection(): ...\n")

    graph = build_graph(appsource.build_index(pkg, thread=False), "app")

    assert [edge.target for edge in graph.edges["app.a"]] == ["app.b"]
    assert [cycle.members for cycle in graph.find_cycles()] == [("app.a", "app.b")]


def test_cycle_is_kept_when_import_target_is_missing(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "__init__.py", "from app.a import x\n")
    _write(pkg / "a.py", "from app.gone import y\n")

    graph = build_graph(appsource.build_index(pkg, thread=False), "app")

    assert [cycle.members for cycle in graph.find_cycles()] == [("app", "app.a")]


def test_star_import_of_test_or_production_module_does_not_end_with_wildcard(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    _write(pkg / "__init__.py")
    _write(pkg / "prod.py", "VAL = 1\n")
    _write(pkg / "tests" / "__init__.py")
    _write(pkg / "tests" / "helper.py", "X = 1\n")
    _write(pkg / "core.py", "from app.tests import *\nfrom app.prod import *\n")

    graph = build_graph(appsource.build_index(pkg, thread=False), "app")
    targets = [edge.target for edge in graph.edges.get("app.core", [])]

    assert not any(target.endswith(".*") for target in targets)
    assert "app.tests" in targets
    assert "app.prod" in targets


class _CountingFrozenSet(frozenset[str]):
    lookups: int
    iterations: int

    def __new__(cls, items: Iterable[str]) -> Self:
        obj = super().__new__(cls, items)
        obj.lookups = 0
        obj.iterations = 0
        return obj

    def __contains__(self, item: object) -> bool:
        self.lookups += 1
        return super().__contains__(item)

    def __iter__(self) -> Iterator[str]:
        self.iterations += 1
        return super().__iter__()


def test_build_graph_resolves_excluded_tests_by_prefix_not_full_scan() -> None:
    module_count = 1000
    modules = {
        f"app.m{i:04d}": ModuleInfo(
            f"app.m{i:04d}",
            Path(f"app/m{i:04d}.py"),
            ast.parse(f"import app.m{(i + 1) % module_count:04d}.sub\n"),
            (f"app.m{(i + 1) % module_count:04d}.sub",),
            (),
        )
        for i in range(module_count)
    }
    excluded = _CountingFrozenSet(f"app.tests.t{i:04d}" for i in range(1000))
    index = SourceIndex(modules=modules, excluded_tests=excluded)

    graph = build_graph(index, "app")

    assert len(graph.edges) == module_count
    assert excluded.iterations == 0
    assert excluded.lookups > 0
    assert excluded.lookups <= module_count * 3
