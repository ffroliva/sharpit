"""SEC-SRC-002: calls of hashlib's MD5 and SHA-1 in the app source.

A direct ``hashlib.md5()`` is seen at run time only by a callback on every call of the process, so the source is read
instead. Names are resolved through Python's scopes: a parameter or function called ``md5`` is not hashlib's.
"""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import cast

from sharpit.engine.appsource import ModuleInfo, source_file
from sharpit.engine.collectors.security import (
    Inputs,
    RuleOutcome,
    Violation,
    outcome,
    source_modules,
    source_violation,
)

_ALGORITHMS = {"md5": "MD5", "sha1": "SHA-1"}
_FUNCTIONS = (*_ALGORITHMS, "new")
# BootUI's names (SecuritySinks.weakDigest): the algorithm, or its object identifier with or without ``OID.``
_WEAK_NAMES = {
    "MD5": re.compile(r"MD5|(OID\.)?1\.2\.840\.113549\.2\.5", re.ASCII | re.IGNORECASE),
    "MD2": re.compile(r"MD2|(OID\.)?1\.2\.840\.113549\.2\.2", re.ASCII | re.IGNORECASE),
    "SHA-1": re.compile(r"SHA(-?1)?|(OID\.)?1\.3\.14\.3\.2\.26", re.ASCII | re.IGNORECASE),
}

_MODULE = "hashlib"
_TRACKED = (_MODULE, *_FUNCTIONS)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NAMED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
_BLOCKS = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.Match,
)  # fmt: skip
_RUNS_FIRST = {"generators": 0, "value": 1, "iter": 1}  # evaluated before the names beside them are bound


@dataclass(eq=False)
class _Scope:
    parent: _Scope | None = None
    is_class: bool = False
    deferred: bool = False  # a function's body runs after the code around it
    # per name, in order: where it is bound, and what of hashlib it may hold from there on
    bound: dict[str, list[tuple[int, tuple[str, ...]]]] = field(
        default_factory=dict[str, list[tuple[int, tuple[str, ...]]]]
    )
    global_names: set[str] = field(default_factory=set[str])

    def bind(self, name: str, order: int, member: str | None, *, certain: bool) -> None:
        """``certain``: not inside an if, a try, a loop or a with, so it replaces what the name held before."""
        places = self.bound.setdefault(name, [])
        held = () if certain or not places else places[-1][1]
        if member in _TRACKED and member not in held:
            held = (*held, member)
        places.append((order, held))

    def held(self, name: str, order: int) -> tuple[str, ...]:
        """What of hashlib ``name`` may hold for a call at ``order`` in this scope."""
        scope: _Scope | None = self
        deferred = False
        while scope is not None:
            places = scope.bound.get(name, [])
            seen = len(places) if deferred else bisect_left(places, order, key=lambda place: place[0])
            if seen and (scope is self or not scope.is_class):
                return places[seen - 1][1]
            deferred = deferred or scope.deferred
            scope = scope.parent
        return ()


def _imported(node: ast.Import) -> Iterator[tuple[str, str | None]]:
    for alias in node.names:
        yield alias.asname or alias.name.partition(".")[0], _MODULE if alias.name == _MODULE else None


def _imported_from(node: ast.ImportFrom) -> Iterator[tuple[str, str | None]]:
    ours = node.level == 0 and node.module == _MODULE
    for alias in node.names:
        if alias.name != "*":
            yield alias.asname or alias.name, alias.name if ours else None
        elif ours:
            yield from ((name, name) for name in _FUNCTIONS)


def _bindings(node: ast.AST) -> Iterator[tuple[str, str | None]]:
    """The names one node binds in its scope, each with the part of hashlib it then holds."""
    if isinstance(node, ast.Import):
        yield from _imported(node)
    elif isinstance(node, ast.ImportFrom):
        yield from _imported_from(node)
    elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        yield node.id, None
    elif isinstance(node, _NAMED) and node.name is not None:
        yield node.name, None
    elif isinstance(node, ast.MatchMapping) and node.rest is not None:
        yield node.rest, None


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> Iterator[str]:
    arguments = node.args
    if not isinstance(node, ast.Lambda):
        yield from (p.name for p in node.type_params if isinstance(p, ast.TypeVar | ast.TypeVarTuple | ast.ParamSpec))
    yield from (a.arg for a in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs))
    yield from (a.arg for a in (arguments.vararg, arguments.kwarg) if a is not None)


def _children(node: ast.AST) -> list[tuple[str, ast.AST]]:
    """(field, child) pairs in the order Python evaluates them, as far as a binding depends on it."""
    if isinstance(node, ast.AnnAssign) and node.value is None and isinstance(node.target, ast.Name):
        return [("annotation", node.annotation)]  # ``md5: str`` binds nothing
    found: list[tuple[str, ast.AST]] = []
    for name, value in sorted(ast.iter_fields(node), key=lambda pair: _RUNS_FIRST.get(pair[0], 2)):
        items = cast("list[object]", value) if isinstance(value, list) else [value]
        found += [(name, item) for item in items if isinstance(item, ast.AST)]
    return found


def _inner_scope(node: ast.AST, scope: _Scope) -> _Scope | None:
    """The scope ``node`` opens; None when it opens none."""
    if isinstance(node, _FUNCTION_NODES):
        inner = _Scope(scope, deferred=True)
        for name in _parameters(node):
            inner.bind(name, -1, None, certain=True)
        return inner
    if isinstance(node, ast.ClassDef):
        return _Scope(scope, is_class=True)
    return _Scope(scope) if isinstance(node, _COMPREHENSIONS) else None


def _bind_names(node: ast.AST, scope: _Scope, root: _Scope, order: int, certain: bool) -> None:
    """Bind what ``node`` binds, a name that ``scope`` declares global in ``root``."""
    for name, member in _bindings(node):
        is_global = name in scope.global_names
        home = root if is_global else scope
        home.bind(name, order, member, certain=certain and not is_global)


def _calls(tree: ast.Module) -> list[tuple[ast.Call, _Scope, int]]:
    """Every call with its scope and its place in the order of evaluation. No recursion: a long ``a + b + ...`` chain
    nests deeper than Python's stack."""
    root = _Scope()
    calls: list[tuple[ast.Call, _Scope, int]] = []
    stack: list[tuple[ast.AST, _Scope, bool]] = [(tree, root, True)]
    order = 0
    while stack:
        node, scope, certain = stack.pop()
        order += 1
        if isinstance(node, ast.Call):
            calls.append((node, scope, order))
        elif isinstance(node, ast.Global):
            scope.global_names.update(node.names)
        _bind_names(node, scope, root, order, certain)
        inner = _inner_scope(node, scope)
        inside = certain and not isinstance(node, _BLOCKS)
        for name, child in reversed(_children(node)):
            # decorators, defaults, annotations and base classes belong to the scope around the definition
            if inner is not None and (name == "body" or isinstance(node, _COMPREHENSIONS)):
                stack.append((child, inner, True))
            else:
                stack.append((child, scope, inside))
    return calls


def _function(call: ast.Call, scope: _Scope, order: int) -> str | None:
    """The hashlib function in ``_FUNCTIONS`` that ``call`` calls, or may call; None for any other."""
    func = call.func
    if isinstance(func, ast.Name):
        return next((held for held in scope.held(func.id, order) if held in _FUNCTIONS), None)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.attr in _FUNCTIONS:
        return func.attr if _MODULE in scope.held(func.value.id, order) else None
    return None


def _algorithm(call: ast.Call) -> str | None:
    """The weak algorithm a ``hashlib.new`` call names, "" for another one, None when it is not a literal string."""
    name = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    if not isinstance(name, ast.Constant) or not isinstance(name.value, str):
        return None
    return next((algorithm for algorithm, pattern in _WEAK_NAMES.items() if pattern.fullmatch(name.value)), "")


def _use(call: ast.Call) -> str | None:
    """What the call says about ``usedforsecurity``; None when it is the literal False."""
    given = {keyword.arg: keyword.value for keyword in call.keywords}
    value = given.get("usedforsecurity")
    if value is not None and not isinstance(value, ast.Constant):
        return "with a usedforsecurity value that is not a literal."
    if value is None and None in given:
        return "with unpacked arguments that may hold usedforsecurity."
    return None if value is not None and value.value is False else "without usedforsecurity=False."


def _weak_calls(module: ModuleInfo) -> Iterator[tuple[int, str | None]]:
    """The line and the message of each call that asks for a weak digest, or may; no message when the algorithm is not
    a literal."""
    for call, scope, order in sorted(_calls(module.tree), key=lambda found: found[0].lineno):
        function = _function(call, scope, order)
        use = _use(call) if function is not None else None
        if use is None:
            continue
        algorithm = _algorithm(call) if function == "new" else ""
        if algorithm is None:
            yield call.lineno, None
        elif algorithm:
            yield call.lineno, f"hashlib.{function} is called for {algorithm} {use}"
        elif function != "new":
            yield call.lineno, f"hashlib.{function} is called {use}"


def weak_digests(inputs: Inputs) -> RuleOutcome:
    found: dict[str, Violation] = {}  # one finding per location
    unknown = ""  # the first place
    for module in source_modules(inputs):
        if _MODULE not in module.imports:
            continue
        where = source_file(module)
        for line, message in _weak_calls(module):
            if message is None:
                unknown = unknown or f"{where} line {line}"
            else:
                violation = source_violation(where, line, message)
                found.setdefault(violation.target, violation)
    reason = (
        f"hashlib.new takes an algorithm that is not a literal (first at {unknown}), so whether it is weak is unknown."
    )
    return outcome(list(found.values()), bool(unknown), reason)
