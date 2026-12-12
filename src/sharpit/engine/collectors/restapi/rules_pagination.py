"""REST API pagination rule checks."""

from __future__ import annotations

from sharpit.engine.collectors.restapi.rules_common import (
    PAGING_PARAMS,
    READ_METHODS,
    Check,
    each,
    shared_is_collection,
)
from sharpit.engine.spi import ApiRouteInfo


def _page001(route: ApiRouteInfo) -> str | None:
    if not READ_METHODS.intersection(route.methods) or not shared_is_collection(route):
        return None
    if PAGING_PARAMS & {p.lower() for p in route.query_params}:
        return None
    return "collection response without limit/offset/page/cursor parameters"


def _page005(route: ApiRouteInfo) -> str | None:
    if not {"GET", "QUERY"}.intersection(route.methods) or not shared_is_collection(route):
        return None
    unbounded = sorted(
        {
            parameter.name
            for parameter in route.query_param_bounds
            if parameter.numeric is True
            and parameter.has_upper_bound is False
            and parameter.name.lower() in {"size", "pagesize", "page_size", "page-size", "limit"}
        }
    )
    if not unbounded:
        return None
    return (
        f"unbounded page-size query parameter(s) [{', '.join(unbounded)}] declare no @Max, @DecimalMax, or @Range "
        "upper bound"
    )


CHECKS: dict[str, Check] = {
    "RAPI-PAGE-001": each(_page001),
    "RAPI-PAGE-005": each(_page005),
}
