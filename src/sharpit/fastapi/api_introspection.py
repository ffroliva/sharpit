"""REST API route metadata from FastAPI's stored route and dependency objects."""

from __future__ import annotations

import inspect
import re
import types
import typing
from collections.abc import Sequence
from decimal import Decimal
from enum import Enum
from typing import Any, cast

from starlette.responses import Response

from sharpit.engine.spi import ApiQueryParameterBound, ApiRouteInfo, RouteInfo
from sharpit.fastapi.introspection_common import MAX_DEPTH
from sharpit.fastapi.introspection_common import attrs as _attrs
from sharpit.fastapi.introspection_security import authentication_auto_error

_CONVERTER = re.compile(r":[A-Za-z_]\w*(?=\})")  # the schema writes "{name:path}" as "{name}"


def _cached_openapi_operations(schema: object) -> set[tuple[str, str]] | None:
    if type(schema) is not dict:
        return None
    paths = cast(dict[object, object], schema).get("paths")
    if type(paths) is not dict:
        return None
    operations: set[tuple[str, str]] = set()
    methods = ("get", "head", "post", "put", "patch", "delete", "options", "trace")
    for path, item in cast(dict[object, object], paths).items():
        if type(path) is not str or type(item) is not dict:
            return None
        values = cast(dict[object, object], item)
        for method in methods:
            if method in values:
                if type(values[method]) is not dict:
                    return None
                operations.add((method.upper(), path))
    return operations


def openapi_state(app_values: dict[str, object]) -> tuple[bool, bool | None, set[tuple[str, str]] | None]:
    schema = app_values.get("openapi_schema")
    if schema is not None:
        operations = _cached_openapi_operations(schema)
        return True, operations is not None, operations
    openapi_url = app_values.get("openapi_url")
    if type(openapi_url) is str:
        return False, bool(openapi_url), None
    if openapi_url is None and "openapi_url" in app_values:
        return False, False, None
    return False, None, None


def listed_methods(
    methods: tuple[str, ...], path: str, cached_operations: set[tuple[str, str]] | None
) -> frozenset[str] | None:
    """The methods of ``path`` the cached schema lists, or None without a readable cached schema."""
    if cached_operations is None:
        return None
    schema_path = _CONVERTER.sub("", path)
    return frozenset(method.upper() for method in methods if (method, schema_path) in cached_operations)


def documented(route: ApiRouteInfo, schema_present: bool, documentation_available: bool | None) -> bool | None:
    """The route-level flag, for when no cached schema lists the operations one by one."""
    if schema_present:
        return None
    if documentation_available is True:
        return route.include_in_schema
    return route.documented


def _return_annotation(endpoint: object) -> object | None:
    """The resolved return annotation: None when there is none, ``type(None)`` for ``-> None``."""
    try:
        return typing.get_type_hints(endpoint, include_extras=True).get("return")
    except Exception:  # noqa: BLE001 - an unresolvable forward reference: fall back to the raw annotation
        try:
            raw = inspect.signature(endpoint).return_annotation  # pyright: ignore[reportArgumentType]
        except (TypeError, ValueError):
            return None
        if raw is inspect.Signature.empty:
            return None
        return type(None) if raw is None else raw


def _query_params(dependant: object, depth: int = 0) -> tuple[str, ...]:
    """Query parameter names of the route and its sub-dependencies (signature metadata only; nothing is called)."""
    params: Any = getattr(dependant, "query_params", None) or ()
    names = [str(getattr(p, "alias", None) or getattr(p, "name", "")) for p in params]
    if depth < MAX_DEPTH:
        for sub in getattr(dependant, "dependencies", None) or ():
            names.extend(_query_params(sub, depth + 1))
    return tuple(names)


def _static_value(obj: object, name: str) -> tuple[object | None, bool]:
    """Read instance data or a slot without invoking user properties."""
    values = _attrs(obj)
    if name in values:
        return values[name], True
    try:
        descriptor = inspect.getattr_static(type(obj), name)
    except AttributeError:
        return None, False
    if isinstance(descriptor, types.MemberDescriptorType):
        try:
            return object.__getattribute__(obj, name), True
        except Exception:  # noqa: BLE001 - framework drift degrades this evidence to unknown
            return None, False
    return None, False


def _numeric_type(value: object) -> bool | None:
    if value is None:
        return None
    origin = typing.get_origin(value)
    if origin is typing.Annotated:
        args = typing.get_args(value)
        return _numeric_type(args[0]) if args else None
    if origin in (typing.Union, types.UnionType):
        args = [arg for arg in typing.get_args(value) if arg is not type(None)]
        return _numeric_type(args[0]) if len(args) == 1 else None
    return value is int or value is float or value is Decimal


# Pydantic enforces a bound only from these or from an extra that builds its own core schema; a plain extra with a
# ``le`` constrains nothing. A schema hook that ignores its ``le`` is still counted. Matched by name, so neither
# library is imported: ``annotated_types`` comes with pydantic 2 only.
_CONSTRAINT_BASES = frozenset(
    {
        ("annotated_types", "BaseMetadata"),
        ("annotated_types", "GroupedMetadata"),
        ("pydantic.fields", "FieldInfo"),
        ("pydantic.v1.fields", "FieldInfo"),
    }
)


def _is_constraint(value: object) -> bool:
    # it can enforce what it declares; looked up statically, so no application metaclass hook runs
    if inspect.getattr_static(type(value), "__get_pydantic_core_schema__", None) is not None:
        return True
    return any((base.__module__, base.__name__) in _CONSTRAINT_BASES for base in type(value).__mro__)


def _annotated_constraints(value: object) -> list[object]:
    """Constraints of ``Annotated`` types inside the declared type, e.g. ``PageSize | None``."""
    origin = typing.get_origin(value)
    if origin in (typing.Union, types.UnionType):
        return [found for arg in typing.get_args(value) for found in _annotated_constraints(arg)]
    if origin is not typing.Annotated:
        return []
    base, *extras = typing.get_args(value)
    constraints = _annotated_constraints(base)
    for extra in filter(_is_constraint, extras):
        inner, readable = _static_value(extra, "metadata")
        constraints.append(extra)
        if readable and isinstance(inner, list | tuple):
            constraints.extend(cast("list[object]", inner))
    return constraints


def _upper_bound_state(constraint: object, field_info: object) -> tuple[bool, bool]:
    has_bound = False
    unknown = False
    for key in ("le", "lt"):
        value, readable = _static_value(constraint, key)
        if readable and value is not None:
            has_bound = True
        elif not readable and constraint is not field_info:
            try:
                descriptor = inspect.getattr_static(type(constraint), key)
            except AttributeError:
                continue
            unknown = unknown or descriptor is not None
    return has_bound, unknown


def query_parameter_bound(parameter: object, name: str) -> ApiQueryParameterBound:
    """Read numeric type and upper-bound metadata without evaluating route code."""
    try:
        values = _attrs(parameter)
        adapter = values.get("_type_adapter")
        annotation, type_readable = _static_value(adapter, "_type") if adapter is not None else (None, False)
        numeric = _numeric_type(annotation) if type_readable else None
        field_info = values.get("field_info")
        if field_info is None:
            return ApiQueryParameterBound(name, numeric, None)

        info_values = _attrs(field_info)
        metadata, metadata_readable = _static_value(field_info, "metadata")
        if not metadata_readable:
            metadata = ()
        constraints = [field_info]
        if isinstance(metadata, list):
            constraints.extend(cast(list[object], metadata))
        elif isinstance(metadata, tuple):
            constraints.extend(cast(tuple[object, ...], metadata))
        if type_readable:
            constraints.extend(_annotated_constraints(annotation))
        unknown = not metadata_readable and not any(key in info_values for key in ("le", "lt"))
        for constraint in filter(_is_constraint, constraints):
            has_bound, constraint_unknown = _upper_bound_state(constraint, field_info)
            if has_bound:
                return ApiQueryParameterBound(name, numeric, True)
            unknown = unknown or constraint_unknown
        return ApiQueryParameterBound(name, numeric, None if unknown else False)
    # Malformed or changed framework metadata is unknown, never fatal.
    except Exception:  # noqa: BLE001
        return ApiQueryParameterBound(name, None, None)


def _query_param_bounds(dependant: object, depth: int = 0) -> tuple[ApiQueryParameterBound, ...]:
    """Upper-bound evidence for query fields on a route and nested dependencies."""
    params: Any = getattr(dependant, "query_params", None) or ()
    found: list[ApiQueryParameterBound] = []
    for parameter in params:
        try:
            name = str(getattr(parameter, "alias", None) or getattr(parameter, "name", ""))
        except Exception:  # noqa: BLE001 - unreadable name is not useful to the rule
            name = ""
        found.append(query_parameter_bound(parameter, name) if name else ApiQueryParameterBound("", None, None))
    if depth < MAX_DEPTH:
        for sub in getattr(dependant, "dependencies", None) or ():
            found.extend(_query_param_bounds(sub, depth + 1))
    return tuple(found)


def api_route(
    info: RouteInfo,
    route: object,
    overridden: frozenset[tuple[int, int]] | None,
    inherited_dependencies: Sequence[object] = (),
) -> ApiRouteInfo:
    values = _attrs(route)  # a user APIRoute subclass's properties are never run
    endpoint: Any = values.get("endpoint")
    annotation: object = _return_annotation(endpoint)
    dependant = values.get("dependant")
    returns_response = isinstance(annotation, type) and issubclass(annotation, Response)
    status_code = values.get("status_code")
    summary = values.get("summary")
    description = values.get("description")
    tags: Any = values.get("tags") or ()
    include_in_schema = values.get("include_in_schema")
    return ApiRouteInfo(
        methods=info.methods,
        path=info.path,
        declared=info.declared,
        handler=info.handler,
        status_code=status_code if isinstance(status_code, int) else None,
        response_model=values.get("response_model"),
        return_annotation=cast(object, annotation),
        dynamic_response=returns_response or bool(getattr(dependant, "response_param_name", None)),
        has_body=values.get("body_field") is not None,
        query_params=_query_params(dependant),
        query_param_bounds=_query_param_bounds(dependant),
        summary=summary if isinstance(summary, str) else None,
        description=description if isinstance(description, str) else None,
        tags=tuple(str(t.value if isinstance(t, Enum) else t) for t in tags),
        include_in_schema=include_in_schema if type(include_in_schema) is bool else None,
        authentication_auto_error=(
            authentication_auto_error(dependant, overridden, inherited_dependencies)
            if dependant is not None or inherited_dependencies
            else None
        ),
    )
