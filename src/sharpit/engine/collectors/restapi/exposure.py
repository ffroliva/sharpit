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
        for method in route.methods:
            method = method.upper()
            key = method, route.path
            if key in endpoints:
                continue
            if len(endpoints) >= MAX_ROUTES:
                truncated = True
                continue
            # Mask at capture, before the cached report can be returned by any transport.
            path = path_masker.mask_request_path(route.path)
            endpoints[key] = Endpoint(method, path[:MAX_PATH_LENGTH], "UNAVAILABLE", "UNKNOWN")
    ordered = tuple(sorted(endpoints.values(), key=lambda endpoint: (endpoint.path, endpoint.method)))
    return Inventory("PARTIAL", "DECLARED", "", 0, 0, unclassified, truncated, ordered)


def _framework(handler: str) -> bool:
    if not isinstance(handler, str):
        return False
    module = handler.partition(":")[0]
    return module.partition(".")[0] in {"fastapi", "starlette", "sharpit"}


def _valid(route: ApiRouteInfo) -> bool:
    return (
        isinstance(route.path, str)
        and route.path.startswith("/")
        and len(route.path) <= MAX_PATH_LENGTH
        and "?" not in route.path
        and "#" not in route.path
        and "\n" not in route.path
        and "\r" not in route.path
        and bool(route.methods)
        and all(isinstance(method, str) and method.upper() in METHODS for method in route.methods)
    )
