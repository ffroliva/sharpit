"""The host's route endpoints, read from the adapter's own route walk; nothing here calls user code."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from sharpit.engine.spi import RouteInfo

_FRAMEWORK = frozenset({"fastapi", "starlette", "sharpit"})


@dataclass(frozen=True)
class Endpoint:
    """One route as the adapter hands it over (read with ``getattr_static``, never called)."""

    label: str  # "GET /items"
    target: object
    response_model: object = None


def _walk(introspector: object) -> Iterator[tuple[RouteInfo, object]]:
    """Each row with its route object.

    ``api_model()`` carries handler names only, so the objects come from the walk it is built on (``_entries``,
    duck-typed as ``tools.rest_api_service`` does ``api_model``).
    """
    walk: Any = getattr(introspector, "_entries", None)
    if not callable(walk):
        return
    for info, route in cast("Callable[[], Iterable[tuple[RouteInfo, object | None]]]", walk)():
        if route is not None:
            yield info, route


def route_endpoints(introspector: object) -> list[Endpoint]:
    """Each host HTTP route's endpoint and declared response model; framework routes (docs, OpenAPI) are not the
    host's."""
    found: list[Endpoint] = []
    for info, route in _walk(introspector):
        if info.methods == ("WS",) or info.handler.partition(":")[0].partition(".")[0] in _FRAMEWORK:
            continue
        endpoint = inspect.getattr_static(route, "endpoint", None)
        model = inspect.getattr_static(route, "response_model", None)
        found.append(Endpoint(f"{','.join(info.methods)} {info.path}", endpoint, model))
    return found


def endpoint_targets(introspector: object) -> tuple[object, ...]:
    """Every endpoint object the app serves, WebSocket routes included: what the launcher check judges.

    A Flask rule names its endpoint, so that adapter hands over its view functions. An unreadable app gives none.
    """
    try:
        views: Any = getattr(introspector, "view_functions", None)
        if callable(views):
            return tuple(cast("Iterable[object]", views()))
        found = [inspect.getattr_static(route, "endpoint", None) for _, route in _walk(introspector)]
    except Exception:  # noqa: BLE001 - introspection degrades; never crashes the host (safety 5)
        return ()
    return tuple(target for target in found if target is not None)
