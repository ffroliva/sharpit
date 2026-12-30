"""Bounded REST API exposure inventory (port of BootUI ``RestApiExposureService``)."""

from __future__ import annotations

from dataclasses import dataclass

from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.spi import ApiModel, ApiRouteInfo

MAX_ROUTES = 1000
MAX_INSPECTED = 10000
MAX_PATH_LENGTH = 2048
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "ANY"})


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    documentation: str
    authentication: str
    undocumented: bool = False
    unauthenticated_mutation: bool = False

    def to_dto(self) -> dict[str, object]:
        return {
            "method": self.method,
            "path": self.path,
            "documentation": self.documentation,
            "authentication": self.authentication,
            "undocumented": self.undocumented,
            "unauthenticatedMutation": self.unauthenticated_mutation,
        }


@dataclass(frozen=True)
class Inventory:
    status: str
    source: str
    message: str
    undocumented_count: int
    unauthenticated_mutation_count: int
    unclassified_routes: int
    truncated: bool
    endpoints: tuple[Endpoint, ...]

    def to_dto(self) -> dict[str, object]:
        return {
            "status": self.status,
            "source": self.source,
            "message": self.message,
            "undocumentedCount": self.undocumented_count,
            "unauthenticatedMutationCount": self.unauthenticated_mutation_count,
            "unclassifiedRoutes": self.unclassified_routes,
            "truncated": self.truncated,
            "endpoints": [endpoint.to_dto() for endpoint in self.endpoints],
        }


def not_scanned() -> dict[str, object]:
    return {
        "status": "NOT_SCANNED",
        "source": "UNKNOWN",
        "message": "Run REST API checks to inspect API exposure.",
        "undocumentedCount": 0,
        "unauthenticatedMutationCount": 0,
        "unclassifiedRoutes": 0,
        "truncated": False,
        "endpoints": [],
    }


def collect(model: ApiModel) -> Inventory:
    """Snapshot declared application routes; evidence not supplied by an adapter remains unknown."""
    if model.exposure_available is False:
        return Inventory("UNAVAILABLE", "UNKNOWN", "Application route mappings are not available.", 0, 0, 0, False, ())
    endpoints, unclassified, truncated = _capture_routes(model)
    undocumented = sum(endpoint.undocumented for endpoint in endpoints.values())
    unknown = model.exposure_available is None or any(
        endpoint.documentation in {"UNKNOWN", "UNAVAILABLE"} or endpoint.authentication == "UNKNOWN"
        for endpoint in endpoints.values()
    )
    no_documentation = not endpoints and model.documentation_available is False
    return _inventory(endpoints, undocumented, unclassified, truncated, unknown, no_documentation)


def _capture_routes(model: ApiModel) -> tuple[dict[tuple[str, str], Endpoint], int, bool]:
    endpoints: dict[tuple[str, str], Endpoint] = {}
    unclassified = 0
    truncated = False
    path_masker = Masker(Exposure.METADATA_ONLY, True)
    inspected = 0
    for route in model.routes:
        inspected += 1
        if inspected > MAX_INSPECTED:
            truncated = True
            break
        if _framework(route.handler):
            continue
        if not _valid(route):
            unclassified += 1
            continue
        unclassified += sum(not _known(method) for method in route.methods)
        truncated |= _capture_route(route, model, endpoints, path_masker)
    return endpoints, unclassified, truncated


def _capture_route(
    route: ApiRouteInfo,
    model: ApiModel,
    endpoints: dict[tuple[str, str], Endpoint],
    masker: Masker,
) -> bool:
    truncated = False
    for method in (value.upper() for value in route.methods if _known(value)):
        key = method, route.declared or route.path  # two routes that differ only in a secret are two routes
        if key in endpoints:
            continue
        if len(endpoints) >= MAX_ROUTES:
            truncated = True
            continue
        # Mask at capture, before the cached report can be returned by any transport.
        path = masker.mask_request_path(route.path)
        available = route.documentation_available
        documentation = _documentation(model.documentation_available if available is None else available, route, method)
        authentication = "RESTRICTED" if route.authentication_auto_error is True else "UNKNOWN"
        endpoints[key] = Endpoint(
            method,
            path,
            documentation,
            authentication,
            documentation == "UNDOCUMENTED",
        )
    return truncated


def _inventory(
    endpoints: dict[tuple[str, str], Endpoint],
    undocumented: int,
    unclassified: int,
    truncated: bool,
    unknown: bool,
    no_documentation: bool,
) -> Inventory:
    ordered = tuple(sorted(endpoints.values(), key=lambda endpoint: (endpoint.path, endpoint.method)))
    message = ""
    if any(endpoint.authentication == "UNKNOWN" for endpoint in ordered):
        message = "Authentication is unknown for some endpoints."
    documentation = {endpoint.documentation for endpoint in ordered}
    if no_documentation:
        documentation.add("UNAVAILABLE")
    if "UNAVAILABLE" in documentation:
        scope = "" if documentation == {"UNAVAILABLE"} else " for some endpoints"
        message = f"{message} Documentation is unavailable{scope}.".strip()
    return Inventory(
        "PARTIAL" if unknown or unclassified or truncated else "AVAILABLE",
        "DECLARED",
        message,
        undocumented,
        0,
        unclassified,
        truncated,
        ordered,
    )


def _documentation(available: bool | None, route: ApiRouteInfo, method: str) -> str:
    if available is False:
        return "UNAVAILABLE"
    if route.documented_methods is not None:
        documented = method in route.documented_methods
    else:
        documented = route.documented if route.documented is not None else route.include_in_schema
    if documented is True:
        return "DOCUMENTED"
    if available is True and documented is False:
        return "UNDOCUMENTED"
    return "UNKNOWN"


def _framework(handler: str) -> bool:
    if type(handler) is not str:
        return False
    module = handler.partition(":")[0]
    return module.partition(".")[0] in {"fastapi", "starlette", "sharpit"}


def _valid(route: ApiRouteInfo) -> bool:
    return (
        type(route.path) is str
        and route.path.startswith("/")
        and len(route.path) <= MAX_PATH_LENGTH
        and "?" not in route.path
        and "#" not in route.path
        and "\n" not in route.path
        and "\r" not in route.path
        and bool(route.methods)
    )


def _known(method: str) -> bool:
    return type(method) is str and method.upper() in METHODS
