"""RAPI-PAGE-005: raw page-size query parameters need a readable upper bound."""

from sharpit.engine.collectors.restapi.rules import scan
from sharpit.engine.spi import ApiQueryParameterBound, ApiRouteInfo


def _route(*bounds: ApiQueryParameterBound, method: str = "GET") -> ApiRouteInfo:
    return ApiRouteInfo(
        (method,),
        "/items",
        "app.items:list_items",
        response_model=list[int],
        return_annotation=list[int],
        query_params=tuple(bound.name for bound in bounds),
        query_param_bounds=bounds,
    )


def test_page_size_rule_reports_only_readable_unbounded_numeric_query_parameters():
    # derived: row 15 requires unreadable FastAPI bounds to remain unknown and not become findings.
    routes = [
        _route(ApiQueryParameterBound("size", True, False)),
        _route(ApiQueryParameterBound("pageSize", True, True)),
        _route(ApiQueryParameterBound("limit", True, None)),
        _route(ApiQueryParameterBound("size", None, False)),
        _route(ApiQueryParameterBound("size", False, False)),
    ]

    results = [{result.id: result for result in scan([route], ())}.get("RAPI-PAGE-005") for route in routes]

    assert results[0] is not None
    assert results[0].status == "VIOLATION"
    assert results[0].severity == "LOW"
    assert results[1] is not None
    assert results[1].status == "PASS"
    assert results[2] is not None
    assert results[2].status == "PASS"
    assert results[3] is not None
    assert results[3].status == "PASS"
    assert results[4] is not None
    assert results[4].status == "PASS"
    query = _route(ApiQueryParameterBound("limit", True, False), method="QUERY")
    query_result = {result.id: result for result in scan([query], ())}.get("RAPI-PAGE-005")
    assert query_result is not None
    assert query_result.status == "VIOLATION"


def test_page_size_rule_requires_collection_read_handler():
    # ported: RestApiContractDefectRulesTests.rawPageSizeParametersWithoutUpperBoundAreReportedOnSpringAndJaxRs
    read = _route(ApiQueryParameterBound("size", True, False))
    write = ApiRouteInfo(
        ("POST",),
        "/items",
        "app.items:create_items",
        response_model=list[int],
        query_params=("size",),
        query_param_bounds=(ApiQueryParameterBound("size", True, False),),
    )
    single = ApiRouteInfo(
        ("GET",),
        "/items/{item_id}",
        "app.items:get_item",
        response_model=int,
        query_params=("size",),
        query_param_bounds=(ApiQueryParameterBound("size", True, False),),
    )

    read_result = {result.id: result for result in scan([read], ())}.get("RAPI-PAGE-005")
    write_result = {result.id: result for result in scan([write], ())}.get("RAPI-PAGE-005")
    single_result = {result.id: result for result in scan([single], ())}.get("RAPI-PAGE-005")

    assert read_result is not None
    assert read_result.status == "VIOLATION"
    assert write_result is not None
    assert write_result.status == "PASS"
    assert single_result is not None
    assert single_result.status == "PASS"


def test_page_size_rule_matches_bootui_parameter_name_aliases():
    routes = [_route(ApiQueryParameterBound(name, True, False)) for name in ("page_size", "page-size")]

    results = [{result.id: result for result in scan([route], ())}["RAPI-PAGE-005"] for route in routes]

    assert results[0].status == "VIOLATION"
    assert results[1].status == "VIOLATION"
