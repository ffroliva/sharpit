"""AST import graph and cycle detection for application packages (spec §5.5)."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from sharpit.engine.appsource import ModuleInfo, SourceIndex


@dataclass(frozen=True)
class ImportEdge:
    source: str
    target: str
    line: int
    path: Path


@dataclass(frozen=True)
class Cycle:
    members: tuple[str, ...]
    edges: tuple[ImportEdge, ...] = ()


def _is_type_checking(node: ast.expr) -> bool:
    if isinstance(node, ast.Name) and node.id == "TYPE_CHECKING":
        return True
    return isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING"


def _walk_ast(tree: ast.AST) -> Iterator[ast.AST]:
    """Walk AST nodes excluding the bodies of ``if TYPE_CHECKING:`` blocks."""
    stack = [tree]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, ast.If) and _is_type_checking(current.test):
            stack.extend(reversed(current.orelse))
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _package_of(module_name: str, path: Path) -> str:
    return module_name if path.name == "__init__.py" else module_name.rpartition(".")[0]


def _resolve_relative(package: str, level: int, module: str | None) -> str | None:
    parts = package.split(".") if package else []
    keep = len(parts) - level + 1
    if level and keep <= 0:
        return None
    base = parts[:keep] if level else []
    return ".".join([*base, module] if module else base)


@dataclass
class ImportGraph:
    nodes: set[str] = field(default_factory=set[str])
    edges: dict[str, list[ImportEdge]] = field(default_factory=dict[str, list[ImportEdge]])
    packages: set[str] = field(default_factory=set[str])
    app_package: str | None = None

    def find_cycles(self) -> list[Cycle]:
        """Tarjan strongly connected components of size >= 2 over module edges."""
        return _tarjan_cycles(self.nodes, self.edges)

    def find_package_cycles(self) -> list[Cycle]:
        """Tarjan strongly connected components of size >= 2 over package-level projections."""
        pkg_nodes: set[str] = set()
        pkg_edges: dict[str, list[ImportEdge]] = {}
        for source, edges in self.edges.items():
            src_pkg = source if source in self.packages else source.rpartition(".")[0]
            pkg_nodes.add(src_pkg)
            for edge in edges:
                tgt_pkg = edge.target if edge.target in self.packages else edge.target.rpartition(".")[0]
                if src_pkg != tgt_pkg:
                    pkg_nodes.add(tgt_pkg)
                    pkg_edges.setdefault(src_pkg, []).append(ImportEdge(src_pkg, tgt_pkg, edge.line, edge.path))
        return _tarjan_cycles(pkg_nodes, pkg_edges)


@dataclass
class _Tarjan:
    """Iterative Tarjan SCC (an import chain can be deeper than the interpreter's recursion limit)."""

    edges: dict[str, list[ImportEdge]]
    successors: dict[str, list[str]]
    indices: dict[str, int] = field(default_factory=dict[str, int])
    lowlinks: dict[str, int] = field(default_factory=dict[str, int])
    stack: list[str] = field(default_factory=list[str])
    on_stack: set[str] = field(default_factory=set[str])
    cycles: list[Cycle] = field(default_factory=list[Cycle])

    def _enter(self, v: str) -> Iterator[str]:
        self.indices[v] = self.lowlinks[v] = len(self.indices)
        self.stack.append(v)
        self.on_stack.add(v)
        return iter(self.successors[v])

    def visit(self, root: str) -> None:
        work = [(root, self._enter(root))]
        while work:
            v, successors = work[-1]
            w = next(successors, None)
            if w is None:
                work.pop()
                if work:
                    parent = work[-1][0]
                    self.lowlinks[parent] = min(self.lowlinks[parent], self.lowlinks[v])
                if self.lowlinks[v] == self.indices[v]:
                    self._pop_component(v)
            elif w not in self.indices:
                work.append((w, self._enter(w)))
            elif w in self.on_stack:
                self.lowlinks[v] = min(self.lowlinks[v], self.indices[w])

    def _pop_component(self, v: str) -> None:
        scc: list[str] = []
        while self.stack:
            top = self.stack.pop()
            self.on_stack.remove(top)
            scc.append(top)
            if top == v:
                break
        if len(scc) > 1:
            members = set(scc)
            cycle_edges = [e for src in scc for e in self.edges.get(src, []) if e.target in members]
            self.cycles.append(Cycle(members=tuple(sorted(scc)), edges=tuple(cycle_edges)))


def _tarjan_cycles(nodes: set[str], edges: dict[str, list[ImportEdge]]) -> list[Cycle]:
    successors = {v: [e.target for e in edges.get(v, []) if e.target in nodes] for v in nodes}
    tarjan = _Tarjan(edges, successors)
    for node in sorted(nodes):
        if node not in tarjan.indices:
            tarjan.visit(node)
    return sorted(tarjan.cycles, key=lambda c: (len(c.members), c.members[0]))


def _find_module_target(candidate: str, known_modules: dict[str, ModuleInfo]) -> str | None:
    if candidate in known_modules:
        return candidate
    parts = candidate.split(".")
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in known_modules:
            return prefix
    return None


def _excluded_test_target(candidate: str, excluded_tests: frozenset[str]) -> bool:
    return any(candidate == excluded or candidate.startswith(f"{excluded}.") for excluded in excluded_tests)


def _import_targets(node: ast.Import | ast.ImportFrom, package: str, index: SourceIndex) -> Iterator[str | None]:
    """The module target each name of an import statement resolves to."""
    known = index.modules
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield (
                alias.name
                if _excluded_test_target(alias.name, index.excluded_tests)
                else _find_module_target(alias.name, known)
            )
        return
    base_target = _resolve_relative(package, node.level, node.module)
    if not base_target:
        return
    for alias in node.names:
        combined = f"{base_target}.{alias.name}"
        yield (
            combined
            if _excluded_test_target(combined, index.excluded_tests)
            else _find_module_target(combined, known) or _find_module_target(base_target, known)
        )


def _module_edges(mod_name: str, mod_info: ModuleInfo, index: SourceIndex, base_pkgs: set[str]) -> list[ImportEdge]:
    package = _package_of(mod_name, mod_info.path)
    edges: list[ImportEdge] = []
    seen: set[str] = set()
    for node in _walk_ast(mod_info.tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        for target in _import_targets(node, package, index):
            if (
                target
                and target != mod_name
                and target not in seen
                and any(target == p or target.startswith(f"{p}.") for p in base_pkgs)
            ):
                seen.add(target)
                edges.append(ImportEdge(mod_name, target, node.lineno, mod_info.path))
    return edges


def build_graph(index: SourceIndex, app_package: str | None = None) -> ImportGraph:
    """Build application internal module import graph from SourceIndex."""
    graph = ImportGraph()
    graph.app_package = app_package
    known = index.modules
    graph.nodes.update(known)
    graph.packages.update(name for name, info in known.items() if info.path.name == "__init__.py")

    base_pkgs = {app_package} if app_package else {m.partition(".")[0] for m in known if m}

    for mod_name, mod_info in known.items():
        graph.edges[mod_name] = _module_edges(mod_name, mod_info, index, base_pkgs)

    return graph
