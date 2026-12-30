"""FastAPI ``AppIntrospector``: routes for the mappings panel, dependency providers for the beans panel."""

from __future__ import annotations

import functools
import inspect
import re
import sys
import sysconfig
import types
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from starlette.applications import Starlette
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.routing import BaseRoute, Host, Mount, Route, WebSocketRoute, compile_path

from sharpit.engine.spi import (
    NOT_FASTAPI,
    ApiModel,
    ApiRouteInfo,
    AppInfo,
    MiddlewareFacts,
    ProviderInfo,
    RouteInfo,
    SecuredRoute,
    SecurityChain,
    SecurityFacts,
    SecurityModel,
    SecurityScheme,
    opaque_mount_limitation,
)
from sharpit.fastapi.api_introspection import (
    api_route,
    documented,
    listed_methods,
    openapi_state,
    query_parameter_bound,
)
from sharpit.fastapi.capture_exceptions import WrappingHandlers
from sharpit.fastapi.introspection_common import (
    MAX_DEPTH,
    OWN_MODULE_PREFIX,
    as_objects,
    dotted,
    frontend_group_items,
    low_priority_routes,
)
from sharpit.fastapi.introspection_common import (
    attrs as _attrs,
)
from sharpit.fastapi.introspection_errors import error_handler_infos, handler_name
from sharpit.fastapi.introspection_security import (
    dependency_node,
    inherited_scheme_objects,
    may_be_replaced,
    middleware_facts,
    middleware_instance_fact,
    overridden_calls,
    scheme_objects,
    scheme_urls,
    stack_middleware,
    wrapped_middleware,
)

_api_route = api_route
_query_parameter_bound = query_parameter_bound  # compatibility for existing test imports


class _FastAPIClasses(NamedTuple):
    apps: tuple[type, ...]
    routes: tuple[type, ...]
    websocket_routes: tuple[type, ...]


@functools.cache  # on first use: importing FastAPI here would load it in every pytest process (the plugin imports us)
def _fastapi_classes() -> _FastAPIClasses:
    """FastAPI's app, route and websocket route classes; the extra is optional, and an empty tuple matches no class."""
    try:
        from fastapi.applications import FastAPI  # noqa: PLC0415
        from fastapi.routing import APIRoute, APIWebSocketRoute  # noqa: PLC0415
    except ImportError:
        return _FastAPIClasses((), (), ())
    return _FastAPIClasses((FastAPI,), (APIRoute,), (APIWebSocketRoute,))


def _version(dist: str) -> str | None:
    try:
        return version(dist)
    except PackageNotFoundError:
        return None


_MOUNT_SUFFIX = "/{path}"
_UNEXPANDED_ROUTER = "<unexpanded include_router>"
_ANY_PATH = "(any)"


@functools.cache
def _known_routes() -> tuple[type, ...]:
    """The route classes the mappings classify, and subclasses: a route_class stays classified."""
    fastapi = _fastapi_classes()
    return (*fastapi.routes, *fastapi.websocket_routes, WebSocketRoute, Route)


def _schema_of(app: object) -> tuple[bool, bool | None, set[tuple[str, str]] | None]:
    """The OpenAPI state of an app: only a FastAPI app serves a schema."""
    if not issubclass(type(app), _fastapi_classes().apps):
        return False, False, None
    return openapi_state(_attrs(app))


def _qualified(obj: object) -> str:
    """``module:qualname`` of a callable (a class for instances); never ``repr``, which can carry closure values."""
    while issubclass(type(obj), functools.partial):  # type(): a mounted object's ``__class__`` is host code
        obj = cast("functools.partial[object]", obj).func
    if inspect.getattr_static(obj, "__qualname__", None) is None:  # static: an instance's ``__getattr__`` never runs
        obj = type(obj)
    return f"{getattr(obj, '__module__', None) or '?'}:{getattr(obj, '__qualname__', '?')}"


def _exception_handler_name(handler: object) -> str:
    try:
        return handler_name(handler)[0]  # sharpit's capture wrapper is unwrapped to the host's own handler
    except ValueError:  # a ``__wrapped__`` loop
        return "UNRESOLVED"


def _source_target(obj: object) -> object:
    while isinstance(obj, functools.partial):
        obj = obj.func  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not (inspect.isfunction(obj) or inspect.ismethod(obj) or inspect.isclass(obj)):
        obj = type(obj)  # a callable instance is defined by its class
    return inspect.unwrap(obj) if callable(obj) else obj


def _first_line(target: object) -> int | None:
    """The definition's line from compiled metadata; the source file is never opened (spec §4.4)."""
    code = getattr(target, "__code__", None)  # a function, or a bound method's function
    if isinstance(code, types.CodeType):
        return code.co_firstlineno
    if not inspect.isclass(target):
        return None
    own = _attrs(target)
    line = own.get("__firstlineno__")  # Python 3.13+
    if isinstance(line, int):
        return line
    # 3.12: the class's first own function (its ``def`` line, not the ``class`` line)
    # type() checks only: isinstance() or getattr() would run a class-level proxy's own code
    funcs: list[object] = [
        cast(Any, v).__func__ if issubclass(type(v), staticmethod | classmethod) else v for v in own.values()
    ]
    lines = [f.__code__.co_firstlineno for f in funcs if type(f) is types.FunctionType]
    return min(lines, default=None)


def _resource(obj: object) -> str | None:
    """``file:line`` where the provider is defined (``file`` alone when no line is known), or ``None``."""
    try:
        target: Any = _source_target(obj)
        source = inspect.getsourcefile(target)  # maps the filename; stats it, never reads it
        if not source:
            return None
        line = _first_line(target)
        return f"{source}:{line}" if line is not None else source
    except Exception:  # no source (built-in, C extension, exec'd): the bean stays, without a resource
        return None


def _classify(name: str) -> Literal["APPLICATION", "FRAMEWORK", "PLATFORM", "BOOTUI", "OTHER"]:
    module = name.partition(":")[0]
    top = module.partition(".")[0]
    if not module or module == "?":
        return "OTHER"
    if top == "sharpit":
        return "BOOTUI"
    file = getattr(sys.modules.get(module), "__file__", None)
    if isinstance(file, str):
        path = Path(file)
        if {"site-packages", "dist-packages"} & set(path.parts):  # first: site-packages can sit inside the stdlib dir
            return "FRAMEWORK"
        # By location, not name: an app package called ``email`` outside the stdlib directory is the app's.
        return "PLATFORM" if path.is_relative_to(_STDLIB) else "APPLICATION"
    return "PLATFORM" if top in sys.stdlib_module_names or top == "builtins" else "APPLICATION"  # no file: built-ins


_STDLIB = Path(sysconfig.get_paths()["stdlib"])
_MERGED_LIFESPAN = "_merge_lifespan_context.<locals>.merged_lifespan"
_Overridden = frozenset[tuple[int, int]] | None  # what ``overridden_calls`` returns
_DEPENDENCY_LIFESPAN = "APIRouter._lifespan_dependencies"


def _host_lifespan(lifespan: object) -> object:
    """Unwrap FastAPI's per-``include_router`` merged lifespan back to the host's own (closure read, never called).

    FastAPI >= 0.166 also merges its own start of lifespan dependencies in front of the host's lifespan.
    shortcut: relies on FastAPI-private ``merged_lifespan``/``original_context``/``nested_context`` and
    ``_lifespan_dependencies``; any drift returns the input unchanged.
    """
    try:
        current = lifespan
        for _ in range(MAX_DEPTH):
            inner: Any = getattr(current, "__wrapped__", None)
            if inner is None or not str(getattr(current, "__qualname__", "")).endswith(_MERGED_LIFESPAN):
                return current
            cells = dict(zip(inner.__code__.co_freevars, inner.__closure__ or (), strict=False))
            if "original_context" not in cells:
                return current
            current = cells["original_context"].cell_contents
            if getattr(current, "__qualname__", "") == _DEPENDENCY_LIFESPAN:
                current = cells["nested_context"].cell_contents
        return current
    except Exception:  # noqa: BLE001 - private layout drifted: show what the router holds
        return lifespan


def _dependant_of(call: object) -> object | None:
    """The sub-dependency tree FastAPI would build for an override (signature only; nothing is called)."""
    from fastapi.dependencies.utils import get_dependant  # noqa: PLC0415 - FastAPI is optional for sharpit

    return get_dependant(path="", call=call)  # pyright: ignore[reportArgumentType]


def _router_dependencies(app: object) -> tuple[object, ...]:
    router: object | None = _attrs(app).get("router")
    return as_objects(_attrs(router).get("dependencies", ())) if router is not None else ()


def _produces(route: object) -> str | None:
    response_class: Any = _attrs(route).get("response_class")
    response_class = getattr(response_class, "value", response_class)  # FastAPI wraps defaults in DefaultPlaceholder
    media_type = getattr(response_class, "media_type", None)
    return media_type if isinstance(media_type, str) else None


def _consumes(route: object) -> str | None:
    media_type = getattr(getattr(_attrs(route).get("body_field"), "field_info", None), "media_type", None)
    return media_type if isinstance(media_type, str) else None


def _framework(handler: str) -> bool:
    return handler.partition(":")[0].partition(".")[0] in ("fastapi", "starlette", "sharpit")


def _backend_types(wrappers: Sequence[object]) -> list[str]:
    """The backend type of each ``AuthenticationMiddleware`` in ``wrappers``."""
    backends = [_attrs(w).get("backend") for w in wrappers if issubclass(type(w), AuthenticationMiddleware)]
    return [dotted(type(backend)) for backend in backends if backend is not None]


def _served_as_is(app: object) -> bool:
    """A framework app with no security of its own (``StaticFiles``); a wrapped or Starlette app is the user's."""
    inner = wrapped_middleware(app)[1]
    return not issubclass(type(inner), Starlette) and _framework(_qualified(inner))


def _scopes(node: object) -> tuple[str, ...]:
    # FastAPI >= 0.120 keeps a node's own scopes in ``own_oauth_scopes``; 0.115 in ``security_scopes``.
    raw: Any = getattr(node, "own_oauth_scopes", None) or getattr(node, "security_scopes", None) or ()
    return tuple(str(s) for s in raw)


def _schemes_in(
    node: object,
    scopes: tuple[str, ...],
    depth: int,
    out: list[SecurityScheme],
    base: type,
    overridden: _Overridden,
    replaced: bool = False,
) -> bool:
    """Append every scheme in ``node``'s tree to ``out``; True when one was found. Nothing is called."""
    scopes = (*scopes, *_scopes(node))
    call: object = getattr(node, "call", None)
    replaced = replaced or may_be_replaced(call, overridden)
    if issubclass(type(call), base):  # type(), not isinstance(): a user ``__class__`` property is never run
        auto: object = inspect.getattr_static(call, "auto_error", True)  # a user property is not run either
        unique = tuple(sorted(set(scopes)))  # FastAPI 0.115's security_scopes already hold the parents' scopes
        required = auto if isinstance(auto, bool) else True
        out.append(SecurityScheme(dotted(type(call)), required and not replaced, unique, replaced))
        return True
    found = False
    if depth < MAX_DEPTH:
        for sub in getattr(node, "dependencies", None) or ():
            found = _schemes_in(sub, scopes, depth + 1, out, base, overridden, replaced) or found
    return found


def _optional_nested(node: object, depth: int, base: type) -> bool:
    call = getattr(node, "call", None)
    if issubclass(type(call), base) and inspect.getattr_static(call, "auto_error", True) is False:
        return True
    return depth < MAX_DEPTH and any(
        _optional_nested(sub, depth + 1, base) for sub in getattr(node, "dependencies", None) or ()
    )


def _mount_path(values: dict[str, Any], is_mount: bool) -> str:
    path = values.get("path", "") if is_mount else ""
    return path if isinstance(path, str) else ""


def _path_regex(path: str, prefix_only: bool) -> str | None:
    """Starlette's compiled pattern for ``path`` (framework convertor regexes; no route or convertor is called)."""
    try:
        if not prefix_only:
            return compile_path(path)[0].pattern
        pattern = compile_path(path.removesuffix(_MOUNT_SUFFIX) or "/")[0].pattern
        # Starlette >= 1.11.1 ends a pattern with ``\Z``, older versions with ``$``
        return pattern.removesuffix("$").removesuffix(r"\Z").removesuffix("/") + "(?:/.*)?$"
    except Exception:  # noqa: BLE001 - an unknown convertor: the route cannot be matched statically
        return None


def _stored_routes(app: object) -> list[BaseRoute] | None:
    """Routes from Starlette's stored objects, avoiding Mount.routes descriptor access; None: no route list to read."""
    values = _attrs(app)
    router = values.get("router") if issubclass(type(app), Starlette) else None
    if router is not None:
        values = _attrs(router)
    routes = values.get("routes")
    return cast(list[BaseRoute], [*routes, *low_priority_routes(values)]) if isinstance(routes, list) else None


def inspectable(app: object) -> bool:
    """Whether ``app`` stores a route list this introspector reads: an empty list is confirmed empty, none unknown.

    A class is never an app, whatever its own attributes hold.
    """
    return not issubclass(type(app), type) and _stored_routes(app) is not None


def _route_list(app: object) -> list[BaseRoute]:
    """The stored routes, ``[]`` when there is no route list to read."""
    routes = _stored_routes(app)
    return routes if routes is not None else []


def _secured_route(
    info: RouteInfo,
    route: object,
    chain: int,
    base: type,
    limitations: list[str],
    overridden: _Overridden,
    inherited_dependencies: tuple[object, ...] = (),
    *,
    prefix_only: bool = False,
) -> SecuredRoute:
    regex = _path_regex(info.declared, prefix_only)
    try:
        schemes: list[SecurityScheme] = []
        unknown = False
        unchecked = False
        dependencies: list[object] = list(getattr(_attrs(route).get("dependant"), "dependencies", None) or ())
        dependencies.extend(map(dependency_node, inherited_dependencies))
        for sub in dependencies:
            # route/router/app ``dependencies=[...]`` have no parameter name: a guard whose meaning is unknown
            found = _schemes_in(sub, (), 0, schemes, base, overridden)
            if not found:
                if getattr(sub, "name", "") is None:
                    unknown = True
                else:
                    unchecked = True
            elif _optional_nested(sub, 0, base):
                unchecked = True
    except Exception as exc:  # noqa: BLE001 - FastAPI internals drifted: list the route as unknown; never crash
        limitations.append(f"Route {info.path} could not be inspected ({type(exc).__name__}).")
        return SecuredRoute(info.methods, info.path, info.handler, opaque=True, path_regex=regex, chain=chain)
    replaced = any(scheme.replaced for scheme in schemes)  # what runs instead is not read
    opaque = replaced and not any(scheme.auto_error for scheme in schemes)
    unchecked = unchecked or replaced
    return SecuredRoute(
        info.methods, info.path, info.handler, tuple(dict.fromkeys(schemes)), unknown, opaque, regex, chain, unchecked
    )


class _ProviderGraph:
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
        return key, new

    def visit(self, dependant: object, owner: int | None, depth: int) -> None:
        subs: Any = getattr(dependant, "dependencies", None) or ()
        for sub in list(subs):  # NOSONAR - snapshot: a host thread may add routes while the panel reads
            call = getattr(sub, "call", None)
            if call is None:
                continue
            key, new = self.add(call, "request")  # registered before the edge, so an edge never dangles
            if owner is not None:
                self.edges[owner][key] = None
            if new and depth < MAX_DEPTH:
                self.visit(sub, key, depth + 1)


class FastApiIntrospector:
    def __init__(
        self,
        app: object,
        exclude_mount: str | None = None,
        lifespan: object | None = None,
        shown: Callable[[str], str] = str,
    ) -> None:
        self.app = app
        self.shown = shown  # how a declared path leaves this class: ``Masker.mask_request_path``, segment by segment
        # The host's own lifespan: install() passes it before wrapping ``router.lifespan_context``.
        raw = lifespan if lifespan is not None else _attrs(_attrs(app).get("router")).get("lifespan_context")
        self.lifespan = _host_lifespan(raw) if raw is not None else None
        self.exclude_mount = (exclude_mount or "").rstrip(
            "/"
        ) or None  # sharpit's own mount path: its rows are not the host's

    def _framework(self) -> tuple[str, str | None]:
        app_type = type(self.app)  # type(): a user ``__class__`` or property is never run
        if issubclass(app_type, _fastapi_classes().apps):
            return "FastAPI", _version("fastapi")
        if issubclass(app_type, Starlette):
            return "Starlette", _version("starlette")
        return "Unknown", None

    def serves_fastapi(self) -> bool:
        """True when a walked route is FastAPI's: its class, or the mounted app that serves it; nothing is called."""
        classes = _fastapi_classes()
        owned = (*classes.routes, *classes.websocket_routes)
        for info, route in self._entries():
            owner = self._mount_owners.get(id(info))  # recorded as each row is yielded
            if issubclass(type(route), owned) or (owner is not None and issubclass(type(owner[0]), classes.apps)):
                return True
        return False

    def app_info(self) -> AppInfo:
        values = _attrs(self.app)  # a FastAPI subclass's properties are never run
        title = values.get("title")
        docs_url = values.get("docs_url")
        root_path = values.get("root_path")
        framework, framework_version = self._framework()
        return AppInfo(
            title if isinstance(title, str) else None,
            framework,
            framework_version,
            docs_url if isinstance(docs_url, str) else None,
            self.shown(root_path) if isinstance(root_path, str) else "",
        )

    def routes(self) -> list[RouteInfo]:
        # Read attributes only: no endpoint is called and no OpenAPI schema is built. Walked per call, so routes
        # added after install show up.
        return [info for info, _ in self._entries()]

    def _documentation_of(
        self, info: RouteInfo, route: ApiRouteInfo, root_schema: tuple[bool, bool | None, set[tuple[str, str]] | None]
    ) -> tuple[bool | None, bool | None, frozenset[str] | None]:
        """The documented flag, availability and listed methods, from the app that serves the route."""
        schema, path = root_schema, info.declared
        owner = self._mount_owners.get(id(info))
        if owner is not None:
            app, base = owner
            schema, path = _schema_of(app), path.removeprefix(base.rstrip("/"))
        present, available, operations = schema
        listed = listed_methods(route.methods, path, operations)
        return documented(route, present, available), available, listed

    def api_model(self) -> ApiModel:
        """Route metadata for the REST API advisor: ``APIRoute`` attributes only, never ``app.openapi()``."""
        routes: list[ApiRouteInfo] = []
        limitations: list[str] = []
        root_schema = _schema_of(self.app)
        entries = list(self._entries())  # the walk is complete before any route's overrides are judged
        overridden = overridden_calls(self._walked_apps)
        for info, route in entries:
            if route is None:
                if info.handler == _UNEXPANDED_ROUTER:
                    limitations.append(f"Included router at {info.path} could not be expanded.")
                elif not self._opaque_rows.get(id(info), ((), None, False))[2]:  # StaticFiles serves no API
                    base = info.path.removesuffix(_MOUNT_SUFFIX) or "/"
                    limitations.append(opaque_mount_limitation(base))
            elif not issubclass(type(route), WebSocketRoute) and _attrs(route).get("endpoint") is not None:
                inherited = (
                    self._included_dependencies_by_route.get(id(info), ()) if id(info) in self._fastapi_routes else ()
                )
                api_info = _api_route(info, route, overridden, inherited)
                documented, available, listed = self._documentation_of(info, api_info, root_schema)
                routes.append(
                    replace(
                        api_info, documented=documented, documentation_available=available, documented_methods=listed
                    )
                )
        handlers: Any = _attrs(self.app).get("exception_handlers")
        handler_map = cast(dict[object, object], handlers)
        names = (
            tuple(_exception_handler_name(h) for h in handler_map.values())
            if type(handlers) is dict or type(handlers) is WrappingHandlers
            else ()
        )
        error_handlers, error_limitations = error_handler_infos(self.app, self.exclude_mount, self.shown)
        return ApiModel(tuple(routes), names, (*limitations, *error_limitations), error_handlers, root_schema[1], True)

    def _entries(self) -> Iterator[tuple[RouteInfo, object | None]]:
        self._mounts_by_route: dict[int, tuple[tuple[int, str | None], ...]] = {}
        self._mount_owners: dict[int, tuple[object, str]] = {}  # row id to (innermost mounted app, its prefix)
        self._walked_apps: list[object] = [self.app]  # whose dependency_overrides can replace a route's
        self._included_dependencies_by_route: dict[int, tuple[object, ...]] = {}
        self._fastapi_routes: set[int] = set()  # routes whose enclosing app is FastAPI: dependencies classify
        self._frontend_routes: set[int] = set()  # low-priority ``app.frontend()`` rows: prefix-matched static routes
        # opaque mount rows by id(RouteInfo), as each row is made: (enclosing mounts, own mount, served as is)
        self._opaque_rows: dict[int, tuple[tuple[tuple[int, str | None], ...], int | None, bool]] = {}
        return self._walk(
            _route_list(self.app), "", None, frozenset(), 0,
            top=True,
            included_dependencies=_router_dependencies(self.app),
            in_fastapi=issubclass(type(self.app), _fastapi_classes().apps),
        )  # fmt: skip

    def _walk(
        self,
        routes: list[BaseRoute],
        prefix: str,
        host: str | None,
        path_apps: frozenset[int],
        depth: int,
        *,
        top: bool = False,
        mounts: tuple[tuple[int, str | None], ...] = (),
        included_dependencies: tuple[object, ...] = (),
        in_fastapi: bool = False,
        low_priority: list[tuple[RouteInfo, object | None]] | None = None,
    ) -> Iterator[tuple[RouteInfo, object | None]]:
        """Each listed row with its leaf route object (``None`` for opaque mount / unexpanded rows)."""
        pending: list[tuple[RouteInfo, object | None]] = [] if low_priority is None else low_priority
        for route in cast(list[object], list(routes)):
            # Read the router's plain route list; never call effective-candidate methods.
            route_type: type[object] = type(route)
            if route_type.__module__ == "fastapi.routing" and route_type.__name__ == "_IncludedRouter":
                yield from self._walk_included(
                    route, prefix, host, path_apps, depth, mounts, (included_dependencies, in_fastapi), pending
                )
                continue
            if route_type.__module__ == "fastapi.routing" and route_type.__name__ == "_FrontendRouteGroup":
                pending.extend(self._walk_frontend(route, prefix, host, mounts, (included_dependencies, in_fastapi)))
                continue
            # Only a top-level mount can be sharpit's own; a host's nested mount at the same path is its own.
            route_mro = type(route).__mro__
            is_mount = Mount in route_mro
            is_host = Host in route_mro
            if is_mount and top and _attrs(route).get("path") == self.exclude_mount:
                continue
            if is_mount or is_host:
                yield from self._walk_mounted(route, prefix, host, path_apps, depth, mounts, (is_mount, in_fastapi))
                continue
            if not issubclass(route_type, _known_routes()):  # issubclass(type()): a user ``__class__`` is never run
                # Unknown BaseRoute implementations are opaque; do not inspect even their descriptors.
                yield self._row(RouteInfo((), prefix or _ANY_PATH, "custom route", host, None, None, None)), None
                continue
            info = self._row(self._leaf(cast(BaseRoute, route), prefix, host))
            # Plain Starlette templates are absent on FastAPI and on older Starlette versions.
            row = replace(info, exercise_supported=issubclass(route_type, _fastapi_classes().routes))
            self._remember(row, mounts, included_dependencies, in_fastapi)
            yield row, route
        if low_priority is None:
            yield from pending

    def _remember(
        self, row: RouteInfo, mounts: tuple[tuple[int, str | None], ...], deps: tuple[object, ...], in_fastapi: bool
    ) -> None:
        self._mounts_by_route[id(row)] = mounts
        self._included_dependencies_by_route[id(row)] = deps
        if in_fastapi:
            self._fastapi_routes.add(id(row))

    def _walk_frontend(
        self,
        group: object,
        prefix: str,
        host: str | None,
        mounts: tuple[tuple[int, str | None], ...],
        inherited: tuple[tuple[object, ...], bool],
    ) -> Iterator[tuple[RouteInfo, object | None]]:
        included_dependencies, in_fastapi = inherited
        group_deps, items = frontend_group_items(group, prefix)
        all_deps = (*included_dependencies, *group_deps)
        for methods, full, handler_obj, item in items:
            row = self._row(RouteInfo(methods, full, _qualified(handler_obj), host, None, None, None, False))
            self._remember(row, mounts, all_deps, in_fastapi)
            self._frontend_routes.add(id(row))
            yield row, item

    def _walk_included(
        self,
        route: object,
        prefix: str,
        host: str | None,
        path_apps: frozenset[int],
        depth: int,
        mounts: tuple[tuple[int, str | None], ...],
        inherited: tuple[tuple[object, ...], bool],
        low_priority: list[tuple[RouteInfo, object | None]],
    ) -> Iterator[tuple[RouteInfo, object | None]]:
        included_dependencies, in_fastapi = inherited
        route_values = _attrs(route)
        context_values = _attrs(route_values.get("include_context"))
        include_prefix = context_values.get("prefix")
        base = prefix + include_prefix if isinstance(include_prefix, str) and include_prefix else prefix
        router_values = _attrs(route_values.get("original_router"))
        included_routes = router_values.get("routes")
        inherited_dependencies = (
            *included_dependencies,
            *as_objects(router_values.get("dependencies", ())),
            *as_objects(context_values.get("dependencies", ())),
        )
        if isinstance(included_routes, list):
            all_routes = cast(list[BaseRoute], [*included_routes, *low_priority_routes(router_values)])
            yield from self._walk(
                all_routes, base, host, path_apps, depth + 1,
                mounts=mounts, included_dependencies=inherited_dependencies,
                in_fastapi=in_fastapi, low_priority=low_priority,
            )  # fmt: skip
        else:
            yield self._row(RouteInfo((), base or "/", _UNEXPANDED_ROUTER, host, None, None, None)), None

    def _owned(
        self, rows: Iterator[tuple[RouteInfo, object | None]], owner: tuple[object, str]
    ) -> Iterator[tuple[RouteInfo, object | None]]:
        for row, leaf in rows:
            self._mount_owners.setdefault(id(row), owner)  # the innermost mount sets it first
            yield row, leaf

    def _walk_mounted(
        self,
        route: object,
        prefix: str,
        host: str | None,
        path_apps: frozenset[int],
        depth: int,
        mounts: tuple[tuple[int, str | None], ...],
        kind: tuple[bool, bool],
    ) -> Iterator[tuple[RouteInfo, object | None]]:
        is_mount, in_fastapi = kind
        values = _attrs(route)
        base_app = values.get("_base_app") if is_mount else values.get("app")
        children = _route_list(base_app) if base_app is not None else []
        host_value = values.get("host", host) if not is_mount else host
        inner_host = host_value if isinstance(host_value, str) or host_value is None else host
        base = prefix + _mount_path(values, is_mount)
        child_app = values.get("app")
        if child_app is None:
            return
        app_id = id(child_app)
        self._walked_apps.append(base_app)
        pattern = values.get("path_regex")
        regex = cast(re.Pattern[str], pattern).pattern if is_mount and isinstance(pattern, re.Pattern) else None
        nested_mounts = (*mounts, (id(route), regex))
        # A plain Starlette sub-app is not FastAPI: its routes' dependencies say nothing about its security.
        app_type = type(base_app)
        child_fastapi = in_fastapi and (
            issubclass(app_type, _fastapi_classes().apps) or not issubclass(app_type, Starlette)
        )
        if children and app_id not in path_apps and depth < MAX_DEPTH:
            rows = self._walk(
                children,
                base,
                inner_host,
                path_apps | {app_id},
                depth + 1,
                mounts=nested_mounts,
                included_dependencies=_router_dependencies(base_app) if child_fastapi else (),
                in_fastapi=child_fastapi,
            )
            yield from self._owned(rows, (base_app, base))
        else:
            route_name = values.get("name")
            info = self._row(
                RouteInfo(
                    (),
                    base + _MOUNT_SUFFIX,
                    _qualified(child_app),
                    inner_host,
                    None,
                    None,
                    route_name if isinstance(route_name, str) else None,
                )
            )
            self._opaque_rows[id(info)] = (mounts, id(route), _served_as_is(child_app))
            yield info, None

    def _row(self, info: RouteInfo) -> RouteInfo:
        """The one place a declared path is masked; the template as written stays beside it, for matching only."""
        return replace(info, path=self.shown(info.path), declared=info.path)  # NOSONAR - a listed copy drops new fields

    @staticmethod
    def _leaf(route: BaseRoute, prefix: str, host: str | None) -> RouteInfo:
        values = _attrs(route)
        path = values.get("path")
        full = prefix + path if isinstance(path, str) else prefix or _ANY_PATH  # unknown route types: best effort
        endpoint = values.get("endpoint")
        handler = _qualified(endpoint if endpoint is not None else route)
        name = values.get("name")
        if issubclass(type(route), WebSocketRoute):
            methods: tuple[str, ...] = ("WS",)
        else:
            raw: Any = values.get("methods") or ()
            # Starlette adds HEAD next to GET implicitly; drop it so one GET handler is one row.
            methods = tuple(sorted(m for m in raw if m != "HEAD" or "GET" not in raw))
        return RouteInfo(
            methods, full, handler, host, _produces(route), _consumes(route), name if isinstance(name, str) else None
        )

    def security_model(self) -> SecurityModel:
        """Middleware stacks and each route's security schemes, read from objects FastAPI built; nothing is called."""
        try:
            from fastapi.security.base import SecurityBase  # noqa: PLC0415
        except ImportError:
            return SecurityModel(False, (), (), (), (NOT_FASTAPI,))
        if not issubclass(type(self.app), _fastapi_classes().apps):  # type(): a user ``__class__`` is never run
            return SecurityModel(False, (), (), (), (NOT_FASTAPI,))
        chains: list[SecurityChain] = []
        backends: list[str] = []
        self._chain_by_mount: dict[int, int] = {}
        self._mount_backends: list[str] = []
        self._chains(self.app, None, chains, backends, frozenset(), 0)
        routes: list[SecuredRoute] = []
        limitations: list[str] = []
        websocket_schemes: list[str] = []
        entries = list(self._entries())  # the walk is complete before any route's overrides are judged
        self._overridden = overridden_calls(self._walked_apps)
        for info, route in entries:
            if route is None:  # an opaque mount row: its own mount picks the chain, its path_regex matches it
                mounts, own, served = self._opaque_rows.get(id(info), ((), None, False))
            else:
                mounts, served = self._mounts_by_route.get(id(info), ()), False
                own = mounts[-1][0] if mounts else None
            chain = self._chain_by_mount.get(own, 0) if own is not None else 0
            row = self._security_row(info, route, chain, SecurityBase, limitations, served)
            if row is not None:
                routes.append(replace(row, mounts=mounts))
                websocket_schemes += self._websocket_schemes(info, route, SecurityBase, limitations)
        return SecurityModel(
            True,
            tuple(chains),
            tuple(backends),
            tuple(routes),
            tuple(limitations),
            tuple(websocket_schemes),
            tuple(self._mount_backends),
        )

    def _websocket_schemes(
        self, info: RouteInfo, route: object | None, security_base: type, limitations: list[str]
    ) -> list[str]:
        if not issubclass(type(route), _fastapi_classes().websocket_routes) or id(info) not in self._fastapi_routes:
            return []
        inherited = self._included_dependencies_by_route.get(id(info), ())
        row = _secured_route(info, route, 0, security_base, limitations, self._overridden, inherited)
        return [s.type_name for s in row.schemes]

    def _security_row(
        self,
        info: RouteInfo,
        route: object | None,
        chain: int,
        security_base: type,
        limitations: list[str],
        served: bool,
    ) -> SecuredRoute | None:
        if route is None:
            if info.handler == _UNEXPANDED_ROUTER:
                limitations.append(f"Included router at {info.path} could not be expanded.")
                return None
            return self._opaque_route(info, chain, limitations, served)
        is_frontend = id(info) in self._frontend_routes
        if _framework(info.handler) and not is_frontend:
            return None
        if (issubclass(type(route), _fastapi_classes().routes) or is_frontend) and id(info) in self._fastapi_routes:
            return _secured_route(
                info,
                route,
                chain,
                security_base,
                limitations,
                self._overridden,
                self._included_dependencies_by_route.get(id(info), ()),
                prefix_only=is_frontend,
            )
        if issubclass(type(route), Route):  # a Starlette route, or an APIRoute outside FastAPI: unknown
            return SecuredRoute(
                (), info.path, info.handler, opaque=True, path_regex=_path_regex(info.declared, False), chain=chain
            )
        return SecuredRoute((), info.path, info.handler, opaque=True, path_regex=None, chain=chain)

    def _chains(
        self,
        app: object,
        prefix: str | None,
        chains: list[SecurityChain],
        backends: list[str],
        seen: frozenset[int],
        depth: int,
        inherited: tuple[str, ...] = (),
        mount_id: int | None = None,
        parent_chain: int = 0,
    ) -> None:
        middleware, found, dispatches = stack_middleware(app)
        stack = (*inherited, *middleware)
        own_chain = parent_chain  # a mount that adds no middleware stays on its parent's chain, never a sibling's
        if prefix is None or stack:
            above = chains[parent_chain].dispatches if prefix is not None else ()
            shown = None if prefix is None else self.shown(prefix)
            chains.append(SecurityChain(shown, stack, (*above, *dispatches)))
            backends.extend(found)
            own_chain = len(chains) - 1
        if mount_id is not None:
            self._chain_by_mount[mount_id] = own_chain
        for route, is_mount, child, child_path in self._children(app, prefix is None):
            if id(child) not in seen and depth < MAX_DEPTH:
                # the wrapper's types join the stack; the walk goes on in the sub-app it wraps (nested mounts)
                wrappers, inner = wrapped_middleware(child)
                mount_names = wrappers if is_mount else ()
                self._mount_backends.extend(_backend_types(wrappers))
                self._chains(
                    inner,
                    (prefix or "") + child_path,
                    chains,
                    backends,
                    seen | {id(child)},
                    depth + 1,
                    (*stack, *(dotted(type(w)) for w in mount_names)),
                    id(route),
                    own_chain,
                )

    def _children(self, app: object, top: bool) -> Iterator[tuple[object, bool, object, str]]:
        """(route, is_mount, child app, mount path) of each mount and host of ``app``, sharpit's own left out."""
        routes: list[object] = list(_route_list(app)) if issubclass(type(app), Starlette) else []
        for route in routes:
            route_mro = type(route).__mro__
            is_mount = Mount in route_mro
            is_host = Host in route_mro
            if not (is_mount or is_host):
                continue
            values = _attrs(route)
            if top and is_mount and values.get("path") == self.exclude_mount:
                continue
            child = values.get("app")
            if child is not None:
                yield route, is_mount, child, _mount_path(values, is_mount)

    @staticmethod
    def _opaque_route(info: RouteInfo, chain: int, limitations: list[str], served: bool) -> SecuredRoute:
        if info.path == _ANY_PATH:
            return SecuredRoute((), info.path, info.handler, opaque=True, chain=chain)
        if served:  # StaticFiles and other framework apps: served as is, no security of their own
            return SecuredRoute((), info.path, info.handler, path_regex=_path_regex(info.declared, True), chain=chain)
        base = info.path.removesuffix(_MOUNT_SUFFIX) or "/"
        limitations.append(opaque_mount_limitation(base))
        return SecuredRoute(
            (), info.path, info.handler, opaque=True, path_regex=_path_regex(info.declared, True), chain=chain
        )

    def _collect_route_providers(self, graph: _ProviderGraph) -> None:
        for info, route in self._entries():
            try:
                graph.visit(_attrs(route).get("dependant") if route is not None else None, None, 0)
                for dependency in self._included_dependencies_by_route.get(id(info), ()):
                    node = dependency_node(dependency)
                    key, new = graph.add(getattr(node, "call", None), "request")
                    if new:
                        graph.visit(node, key, 1)
            except Exception:  # noqa: S112 - one odd route must not empty the panel
                continue

    def _collect_override_providers(self, graph: _ProviderGraph) -> dict[int, int]:
        overridden_by: dict[int, int] = {}
        overrides: Any = _attrs(self.app).get("dependency_overrides") or {}
        for original, override in list(overrides.items()):  # NOSONAR - snapshot: a host thread may edit the overrides
            try:
                graph.add(original, "request")
                key, new = graph.add(override, "request")
                overridden_by[id(original)] = key
                if new:
                    graph.visit(_dependant_of(override), key, 1)
            except Exception:  # noqa: S112
                continue
        return overridden_by

    def _collect_singletons(self, graph: _ProviderGraph) -> None:
        middleware: Any = _attrs(self.app).get("user_middleware") or ()
        for entry in list(middleware):  # NOSONAR - snapshot: the middleware list can change while the panel reads
            cls = getattr(entry, "cls", None)  # only the class: args/kwargs (secret keys) are never read
            if cls is not None and not getattr(cls, "__module__", "").startswith(
                OWN_MODULE_PREFIX
            ):  # not sharpit's own
                graph.add(cls, "singleton")
        if self.lifespan is not None:
            graph.add(self.lifespan, "singleton")

    def providers(self) -> list[ProviderInfo]:
        # Read attributes only: no dependency is called, the middleware stack is never built, no OpenAPI schema.
        # Beans are dependency providers; route endpoints are mappings, not beans.
        graph = _ProviderGraph()
        self._collect_route_providers(graph)
        overridden_by = self._collect_override_providers(graph)
        self._collect_singletons(graph)
        found, edges = graph.found, graph.edges

        names: dict[int, str] = {}
        seen: dict[str, int] = {}
        for key, (obj, _) in found.items():
            base = _qualified(obj)
            seen[base] = seen.get(base, 0) + 1
            names[key] = base if seen[base] == 1 else f"{base}#{seen[base]}"
        return [
            ProviderInfo(
                names[key],
                _qualified(obj),
                scope,
                _resource(obj),
                tuple(names[d] for d in edges[key]),
                _classify(names[key]),
                names[overridden_by[key]] if key in overridden_by else None,
            )
            for key, (obj, scope) in found.items()
        ]

    def security_facts(self) -> SecurityFacts:
        """The security advisor's option facts (``vars()``-style reads only; no option value leaves as a value)."""
        try:
            from fastapi.security.base import SecurityBase  # noqa: PLC0415
        except ImportError:
            return SecurityFacts(False, None, (), (), (NOT_FASTAPI,))
        if not issubclass(type(self.app), _fastapi_classes().apps):  # type(): a user ``__class__`` is never run
            return SecurityFacts(False, None, (), (), (NOT_FASTAPI,))
        values = _attrs(self.app)
        openapi_url = values.get("openapi_url")
        limitations: list[str] = []
        middleware = (*middleware_facts(self.app, limitations), *self._mounted_middleware(limitations))
        schemes: dict[int, object] = {}
        websocket_routes_present = False
        for info, route in self._entries():
            websocket_routes_present |= "WS" in info.methods
            if (
                route is not None
                and id(info) in self._fastapi_routes
                and (issubclass(type(route), _fastapi_classes().routes) or id(info) in self._frontend_routes)
            ):
                scheme_objects(_attrs(route).get("dependant"), 0, SecurityBase, schemes)
                inherited_scheme_objects(self._included_dependencies_by_route.get(id(info), ()), SecurityBase, schemes)
        urls = tuple(url for scheme in schemes.values() for url in scheme_urls(scheme))
        debug = values.get("debug") is True
        return SecurityFacts(
            debug,
            openapi_url if isinstance(openapi_url, str) else None,
            middleware,
            urls,
            tuple(limitations),
            websocket_routes_present,
        )

    def _mounted_middleware(self, limitations: list[str]) -> list[MiddlewareFacts]:
        """Each mounted Starlette app's own ``user_middleware`` facts, read like the root's; a middleware instance
        wrapping a mount keeps its options in derived attributes, so its options are a limitation, never a guess."""
        found: list[MiddlewareFacts] = []
        pending: list[tuple[object, str, int]] = [(self.app, "", 0)]
        seen: set[int] = {id(self.app)}
        while pending:
            app, prefix, depth = pending.pop(0)
            for _route, _is_mount, child, path in self._children(app, depth == 0):
                if id(child) in seen or depth >= MAX_DEPTH:
                    continue
                seen.add(id(child))
                here = prefix + path
                label = self.shown(here) or "/"
                wrappers, inner = wrapped_middleware(child)
                found.extend(
                    fact
                    for wrapper in wrappers
                    if (fact := middleware_instance_fact(wrapper, limitations, label)) is not None
                )
                if issubclass(type(inner), Starlette):
                    found.extend(middleware_facts(inner, limitations, label))
                    pending.append((inner, here, depth + 1))
        return found
