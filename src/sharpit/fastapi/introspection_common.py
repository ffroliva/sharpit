"""Static helpers shared by the FastAPI introspection responsibilities."""

from __future__ import annotations

import types
from typing import Any, Literal, cast

MAX_DEPTH = 32
OWN_MODULE_PREFIX = "sharpit."


def dependency_scope(node: object) -> Literal["request", "singleton"]:
    """Map a FastAPI ``Dependant`` scope to sharpit's bean scope; ``lifespan`` runs once per application."""
    scope = getattr(node, "scope", None)
    return "singleton" if type(scope) is str and scope == "lifespan" else "request"


class ProviderGraph:
    """The dependency providers found so far (identity -> object, discovery order) and their direct sub-providers."""

    def __init__(self) -> None:
        self.found: dict[int, tuple[object, Literal["request", "singleton"]]] = {}
        self.edges: dict[int, dict[int, None]] = {}  # identity -> ordered direct sub-provider identities

    def add(self, obj: object, scope: Literal["request", "singleton"]) -> tuple[int, bool]:
        key = id(obj)
        new = key not in self.found
        if new:
            self.found[key] = (obj, scope)
            self.edges[key] = {}
        elif scope == "request":  # used both ways: it also runs per request, so it is not one per application
            self.found[key] = (obj, "request")
        return key, new

    def visit(self, dependant: object, owner: int | None, depth: int) -> None:
        subs: Any = getattr(dependant, "dependencies", None) or ()
        for sub in list(subs):  # NOSONAR - snapshot: a host thread may add routes while the panel reads
            call = getattr(sub, "call", None)
            if call is None:
                continue
            key, new = self.add(call, dependency_scope(sub))  # registered before the edge, so an edge never dangles
            if owner is not None:
                self.edges[owner][key] = None
            if new and depth < MAX_DEPTH:
                self.visit(sub, key, depth + 1)


def shown_methods(raw: object) -> tuple[str, ...]:
    """A route's HTTP methods, sorted; Starlette adds HEAD next to GET: dropped, one GET handler is one row."""
    if not isinstance(raw, set | frozenset | list | tuple):
        return ()
    methods = {m for m in cast(set[object], raw) if isinstance(m, str)}
    return tuple(sorted(methods - {"HEAD"} if "GET" in methods else methods))


def attrs(obj: object) -> dict[str, object]:
    """``obj``'s own attributes, read statically; ``{}`` for an object without ``__dict__``.

    ``object.__getattribute__`` skips a user ``__getattribute__`` and never falls back to ``__getattr__`` (``vars()``
    does both).
    """
    try:
        values = object.__getattribute__(obj, "__dict__")
    # __slots__ (a SQLAlchemy AsyncEngine passed as the app), a built-in, or framework drift: no attributes
    except Exception:  # noqa: BLE001
        return {}
    return cast(dict[str, object], values) if isinstance(values, dict | types.MappingProxyType) else {}


def dotted(cls: object) -> str:
    return f"{getattr(cls, '__module__', None) or '?'}.{getattr(cls, '__qualname__', '?')}"


def as_objects(value: object) -> tuple[object, ...]:
    if isinstance(value, list):
        return tuple(cast(list[object], value))
    if isinstance(value, tuple):
        return cast(tuple[object, ...], value)
    return ()


def private_route_kind(route_type: type[object]) -> str:
    """The class name of one of FastAPI's own route containers; empty for every other class."""
    return route_type.__name__ if route_type.__module__ == "fastapi.routing" else ""


def low_priority_routes(values: dict[str, object]) -> list[object]:
    """Read FastAPI's optional ``_low_priority_routes`` list statically; empty on older FastAPI or drift."""
    low = values.get("_low_priority_routes")
    return list(cast(list[object], low)) if isinstance(low, list) else []


def frontend_group_items(
    group: object, prefix: str
) -> tuple[tuple[object, ...], list[tuple[tuple[str, ...], str, object, object]]]:
    """Extract static ``(methods, full_path, handler_obj, route)`` tuples from a FastAPI ``_FrontendRouteGroup``."""
    values = attrs(group)
    deps = as_objects(values.get("dependencies", ()))
    found: list[tuple[tuple[str, ...], str, object, object]] = []
    for item in as_objects(values.get("routes")):
        item_values = attrs(item)
        route_path = item_values.get("path")
        if not isinstance(route_path, str):
            continue
        joined = prefix if route_path == "/" and prefix else prefix + route_path
        full = joined.rstrip("/") + "/{path}"
        methods = shown_methods(item_values.get("methods"))
        handler_obj = item_values.get("app")
        found.append((methods, full, handler_obj if handler_obj is not None else item, item))
    return deps, found
