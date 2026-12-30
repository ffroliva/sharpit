"""REST API advisor endpoints and tools against a real FastAPI app (spec §7.10, §13.2). Route metadata is read from
``APIRoute`` attributes only: ``app.openapi()`` is never called."""

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, cast

import pytest
from annotated_types import Interval, Le, Lt
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, conint
from starlette.applications import Starlette
from starlette.routing import Route, Router

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from sharpit import install
from sharpit.engine.collectors.restapi.service import OPERATION
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.tools import CallContext, ToolCallError, call_tool
from sharpit.fastapi.introspector import FastApiIntrospector

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api/rest-api"


class Pet(BaseModel):
    name: str


class PetRow(BaseModel):
    """Stands in for a SQLModel ``table=True`` class: pydantic ignores the dunder, the advisor sees a table."""

    __table__ = object()
    name: str


def _app() -> FastAPI:
    app = FastAPI()
    router = APIRouter(prefix="/v1", tags=["pets"])

    @router.get("/pets", summary="List pets")
    def read_pets() -> list[Pet]:  # PAGE-001: a collection without paging parameters
        return []

    @router.get("/rows", summary="Rows")
    def read_rows() -> list[PetRow]:  # DTO-001 through list[...]
        return []

    @router.get("/row", summary="Row")
    def read_row() -> PetRow | None:  # DTO-001 through Optional
        return None

    @router.post("/pets", summary="Create")
    def create_pet(pet: Pet) -> Pet:  # RESP-001: create-like POST with the default 200
        return pet

    @router.delete("/pets/{name}", status_code=204, response_model=None, summary="Gone")
    def remove_pet(name: str) -> Pet:  # RESP-006: the only 204 + content shape FastAPI lets you build
        return Pet(name=name)

    app.include_router(router)

    @app.exception_handler(ValueError)
    async def on_value_error(_request: Request, exc: ValueError) -> Response:  # ERR-001 passes
        return JSONResponse({"error": str(exc)}, status_code=400)

    return app


def _client(state_dir: Path, app: FastAPI | None = None, **options: Any) -> tuple[TestClient, Any]:
    app = app or _app()
    handle = install(app, **{"enabled": "ON", "show_banner": False, "state_dir": str(state_dir), **options})
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False), handle.context


def _ids(report: dict[str, Any]) -> set[str]:
    return {r["id"] for r in report["results"]}


def test_get_before_scan_not_scanned(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    report = client.get(API).json()
    assert (report["scan"]["status"], report["results"]) == ("NOT_SCANNED", [])
    assert report["exposure"]["status"] == "NOT_SCANNED"


def test_scan_finds_fastapi_violations(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    resp = client.post(f"{API}/scan")
    assert resp.status_code == 200
    report = resp.json()
    assert {"RAPI-PAGE-001", "RAPI-DTO-001", "RAPI-RESP-001", "RAPI-RESP-006"} <= _ids(report)
    assert "RAPI-ERR-001" not in _ids(report)
    assert report["handlersAnalyzed"] == 5  # sharpit's own routes and FastAPI's docs routes are not counted
    dto = next(r for r in report["results"] if r["id"] == "RAPI-DTO-001")
    assert dto["violationCount"] == 2
    assert client.get(API).json()["scan"]["status"] == "SCANNED"  # cached


def test_exposure_uses_declared_route_evidence_without_building_openapi(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    app = FastAPI()
    required = HTTPBearer(auto_error=True)
    optional = HTTPBearer(auto_error=False)

    @app.post("/required")
    def required_route(_token: Annotated[Any, Depends(required)]) -> dict[str, bool]:
        return {"ok": True}

    @app.post("/optional")
    def optional_route(_token: Annotated[Any, Depends(optional)]) -> dict[str, bool]:
        return {"ok": True}

    @app.post("/hidden", include_in_schema=False)
    def hidden_route() -> dict[str, bool]:
        return {"ok": True}

    monkeypatch.setattr(app, "openapi", lambda: pytest.fail("scan must not build the OpenAPI schema"))
    client, _ = _client(tmp_state_dir, app)

    inventory = client.post(f"{API}/scan").json()["exposure"]
    endpoints = {endpoint["path"]: endpoint for endpoint in inventory["endpoints"]}

    assert endpoints["/required"]["authentication"] == "RESTRICTED"
    assert endpoints["/optional"]["authentication"] == "UNKNOWN"
    assert endpoints["/hidden"]["documentation"] == "UNDOCUMENTED"
    assert endpoints["/optional"]["documentation"] == "DOCUMENTED"
    assert inventory["unauthenticatedMutationCount"] == 0
    assert inventory["status"] == "PARTIAL"
    assert all(endpoint["authentication"] != "PUBLIC" for endpoint in endpoints.values())
    assert all(endpoint["path"] != "/sharpit/api/rest-api/scan" for endpoint in endpoints.values())


def test_exposure_prefers_an_existing_openapi_cache(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()

    @app.get("/cached")
    def cached_route() -> dict[str, bool]:
        return {"ok": True}

    app.openapi_schema = {"paths": {"/somewhere-else": {"get": {}}}}
    monkeypatch.setattr(app, "openapi", lambda: pytest.fail("scan must not build the OpenAPI schema"))
    client, _ = _client(tmp_state_dir, app)

    inventory = client.post(f"{API}/scan").json()["exposure"]
    endpoint = next(item for item in inventory["endpoints"] if item["path"] == "/cached")

    assert endpoint["documentation"] == "UNDOCUMENTED"
    assert inventory["undocumentedCount"] == 1


def test_invalid_rest_api_naming_config_makes_scan_partial(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch):
    # derived: invalid sharpit settings fail safe and must not be presented as a complete naming assessment.
    monkeypatch.setenv("SHARPIT_REST_API_NAMING_IGNORED_WORDS", "not a word")
    client, _ = _client(tmp_state_dir)

    report = client.post(f"{API}/scan").json()

    assert report["scan"]["status"] == "PARTIAL"


def test_generic_types_unwrapped(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    report = client.post(f"{API}/scan").json()
    dto = next(r for r in report["results"] if r["id"] == "RAPI-DTO-001")
    assert any("read_rows" in v for v in dto["sampleViolations"])
    assert any("read_row " in v for v in dto["sampleViolations"])
    page = next(r for r in report["results"] if r["id"] == "RAPI-PAGE-001")
    assert any("read_pets" in v for v in page["sampleViolations"])


def test_query_parameter_upper_bound_metadata_is_read_from_fastapi_routes(tmp_state_dir: Path):
    # derived: BootUI reads Spring/JAX-RS constraints; FastAPI exposes numeric bounds through Query metadata.
    app = FastAPI()

    @app.get("/items")
    def list_items(size: int = Query(ge=0), pageSize: int = Query(le=100)) -> list[int]:
        return [size, pageSize]

    route = next(route for route in FastApiIntrospector(app).api_model().routes if route.path == "/items")
    bounds = getattr(route, "query_param_bounds", ())

    assert [(bound.name, bound.numeric, bound.has_upper_bound) for bound in bounds] == [
        ("size", True, False),
        ("pageSize", True, True),
    ]
    client, _ = _client(tmp_state_dir, app)
    report = client.post(f"{API}/scan").json()
    page = next(result for result in report["results"] if result["id"] == "RAPI-PAGE-005")
    assert page["violationCount"] == 1
    assert any("[size]" in item for item in page["sampleViolations"])


@pytest.mark.parametrize(
    "bounded",
    [
        Annotated[int, Field(le=100)],
        Annotated[int, Le(100)],
        Annotated[int, Lt(101)],
        Annotated[int, Interval(le=100)],
        Annotated[int, Query(lt=100)],
        conint(le=100),
    ],
)
def test_an_upper_bound_inside_an_optional_annotated_type_is_read(bounded: Any):
    app = FastAPI()

    def list_items(limit=None):  # pyright: ignore[reportUnknownParameterType,reportMissingParameterType]
        return []

    list_items.__annotations__ = {"limit": bounded | None, "return": list[int]}
    app.get("/items")(list_items)  # pyright: ignore[reportUnknownArgumentType]
    assert TestClient(app).get("/items?limit=101").status_code == 422  # FastAPI enforces it

    route = next(route for route in FastApiIntrospector(app).api_model().routes if route.path == "/items")

    assert [(bound.name, bound.has_upper_bound) for bound in route.query_param_bounds] == [("limit", True)]


def test_reading_query_metadata_never_runs_a_metaclass_hook():
    calls: list[str] = []

    class Meta(type):
        def __getattr__(cls, name: str) -> object:
            calls.append(name)
            raise AttributeError(name)

    class Marker(metaclass=Meta):
        pass

    app = FastAPI()

    @app.get("/items")
    def list_items(limit: Annotated[int, Marker()] = 10) -> int:  # pyright: ignore[reportUnusedFunction]
        return limit

    calls.clear()  # building the application runs the hook; only sharpit's reading is under test

    route = next(route for route in FastApiIntrospector(app).api_model().routes if route.path == "/items")

    assert calls == []
    assert [(bound.name, bound.has_upper_bound) for bound in route.query_param_bounds] == [("limit", False)]


class _HelpWithLe:
    def __init__(self) -> None:
        self.le = 100


class _HelpWithMetadata:
    def __init__(self) -> None:
        self.metadata = [Le(100)]


class _HelpWithClassLe:
    le = 100


@pytest.mark.parametrize("extra", [_HelpWithLe(), _HelpWithMetadata(), _HelpWithClassLe()])
def test_a_hand_written_annotated_extra_is_not_an_upper_bound(extra: object):
    app = FastAPI()

    def list_items(limit=None):  # pyright: ignore[reportUnknownParameterType,reportMissingParameterType]
        return []

    list_items.__annotations__ = {"limit": Annotated[int, extra] | None, "return": list[int]}
    app.get("/items")(list_items)  # pyright: ignore[reportUnknownArgumentType]
    assert TestClient(app).get("/items?limit=1000000").status_code == 200  # FastAPI enforces nothing

    route = next(route for route in FastApiIntrospector(app).api_model().routes if route.path == "/items")

    assert [(bound.name, bound.has_upper_bound) for bound in route.query_param_bounds] == [("limit", False)]


def test_unreadable_query_metadata_stays_unknown():
    # derived: a missing or unreadable framework field must not be mistaken for a known unbounded parameter.
    from sharpit.engine.spi import ApiQueryParameterBound
    from sharpit.fastapi.introspector import _query_parameter_bound

    assert _query_parameter_bound(object(), "size") == ApiQueryParameterBound("size", None, None)


def test_openapi_never_called(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch):
    app = _app()

    def boom() -> dict[str, Any]:
        raise AssertionError("app.openapi() must never be called")

    monkeypatch.setattr(app, "openapi", boom)
    client, _ = _client(tmp_state_dir, app)
    assert client.post(f"{API}/scan").status_code == 200


def test_framework_routes_excluded(tmp_state_dir: Path):
    app = FastAPI()  # only FastAPI's own docs routes, plus sharpit's mount

    @app.exception_handler(ValueError)
    async def on_value_error(_request: Request, exc: ValueError) -> Response:  # pyright: ignore[reportUnusedFunction]
        return JSONResponse({}, status_code=400)

    client, _ = _client(tmp_state_dir, app)
    report = client.post(f"{API}/scan").json()
    assert (report["handlersAnalyzed"], report["results"]) == (0, [])


def test_mounted_app_without_routes_is_a_limitation(tmp_state_dir: Path):
    app = _app()

    async def raw(scope: Any, receive: Any, send: Any) -> None:  # an opaque ASGI app: nothing to inspect
        return None

    app.mount("/legacy", raw)
    client, _ = _client(tmp_state_dir, app)
    report = client.post(f"{API}/scan").json()
    assert report["scan"]["status"] == "PARTIAL"
    assert report["evidence"]["limitations"] == ["Mounted application at /legacy has no inspectable routes."]


def test_scan_409_when_busy(tmp_state_dir: Path):
    client, ctx = _client(tmp_state_dir)
    release = ctx.lazy(f"singleflight:{OPERATION}", SingleFlight).try_acquire(OPERATION)
    assert release is not None
    try:
        resp = client.post(f"{API}/scan")
        assert resp.status_code == 409
        assert resp.json()["operation"] == OPERATION
    finally:
        release()
    assert client.post(f"{API}/scan").status_code == 200


def test_scan_read_only_403(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir, panels={"rest-api": {"read_only": True}})
    resp = client.post(f"{API}/scan")
    assert resp.status_code == 403
    assert client.get(API).status_code == 200


def test_violations_paging_and_errors(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    rule = "RAPI-DTO-001"
    assert client.get(f"{API}/rules/{rule}/violations", params={"scanId": "x"}).status_code == 409  # no scan yet
    scan_id = client.post(f"{API}/scan").json()["violationDetails"]["scanId"]
    first = client.get(f"{API}/rules/{rule}/violations", params={"scanId": scan_id, "limit": 1})
    assert first.status_code == 200
    body = first.json()
    assert (body["ruleId"], body["violationCount"], len(body["violations"])) == (rule, 2, 1)
    assert body["page"]["hasMore"] is True
    second = client.get(f"{API}/rules/{rule}/violations", params={"scanId": scan_id, "offset": 1, "limit": 1}).json()
    assert second["violations"] != body["violations"]
    for params, status in (
        ({}, 400),  # blank scanId
        ({"scanId": scan_id, "offset": "-1"}, 400),
        ({"scanId": scan_id, "limit": "0"}, 400),
        ({"scanId": scan_id, "limit": "x"}, 400),
        ({"scanId": "stale"}, 409),
    ):
        resp = client.get(f"{API}/rules/{rule}/violations", params=params)
        assert resp.status_code == status, (params, resp.text)
        assert set(resp.json()) == {"error"}
    resp = client.get(f"{API}/rules/RAPI-MAP-002/violations", params={"scanId": scan_id})
    assert (resp.status_code, resp.json()) == (404, {"error": "Advisor rule has no findings in the current scan."})


def test_unregistered_rapi_id_violations_404_dismissal_400(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    scan_id = client.post(f"{API}/scan").json()["violationDetails"]["scanId"]
    resp = client.get(f"{API}/rules/RAPI-MAP-004/violations", params={"scanId": scan_id})
    assert (resp.status_code, resp.json()) == (404, {"error": "Advisor rule has no findings in the current scan."})
    assert client.post("/sharpit/api/dismissed-rules/RAPI-MAP-004").status_code == 400


def test_dismiss_restore_changes_counts(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    before = client.post(f"{API}/scan").json()["violationsFound"]
    assert client.post("/sharpit/api/dismissed-rules/RAPI-DTO-001").status_code == 200
    report = client.get(API).json()
    assert report["violationsFound"] == before - 1
    assert next(r for r in report["results"] if r["id"] == "RAPI-DTO-001")["dismissed"] is True
    assert client.delete("/sharpit/api/dismissed-rules/RAPI-DTO-001").status_code == 200
    assert client.get(API).json()["violationsFound"] == before


def test_get_rest_api_report_mcp_never_scans(tmp_state_dir: Path):
    client, ctx = _client(tmp_state_dir)
    call = CallContext(ctx, {})
    before = call_tool(call, "get_rest_api_report", {}, via="mcp")
    assert before["scan"]["status"] == "NOT_SCANNED"
    assert before["exposure"]["status"] == "NOT_SCANNED"
    with pytest.raises(ToolCallError) as stale:
        call_tool(call, "get_rest_api_rule_violations", {"id": "RAPI-DTO-001", "scanId": "x"}, via="mcp")
    assert stale.value.status == 409
    assert call_tool(call, "get_rest_api_report", {}, via="mcp")["scan"]["status"] == "NOT_SCANNED"  # still
    scanned = call_tool(call, "rest_api_scan", {}, via="cli")
    scan_id = scanned["violationDetails"]["scanId"]
    assert "exposure" in scanned
    assert "exposure" in call_tool(call, "get_rest_api_report", {}, via="cli")
    page = call_tool(
        call, "get_rest_api_rule_violations", {"id": "RAPI-DTO-001", "scanId": scan_id, "limit": 1}, via="mcp"
    )
    assert (page["violationCount"], len(page["violations"]), page["page"]["hasMore"]) == (2, 1, True)
    with pytest.raises(ToolCallError) as unknown:
        call_tool(call, "get_rest_api_rule_violations", {"id": "RAPI-NOPE-1", "scanId": scan_id}, via="mcp")
    assert unknown.value.status == 404
    assert client.get(API).json()["violationDetails"]["scanId"] == scan_id


def test_vulnerability_fingerprint_is_refused(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir)
    resp = client.post("/sharpit/api/dismissed-rules/vulnerabilities:GHSA-1::pypi:jinja2:0123456789abcdef")
    assert resp.status_code == 400


class _NeverRejects(HTTPBearer):
    async def __call__(self, request: Request) -> None:
        return None


def _authentication(tmp_state_dir: Path, app: FastAPI) -> dict[str, str]:
    client, _ = _client(tmp_state_dir, app)
    endpoints = client.post(f"{API}/scan").json()["exposure"]["endpoints"]
    return {endpoint["path"]: endpoint["authentication"] for endpoint in endpoints}


# new: a scheme that the application replaces, or that never rejects, is not evidence of authentication
def test_exposure_is_unknown_when_the_declared_scheme_does_not_run(tmp_state_dir: Path):
    scheme, wrapped, mounted, routed = HTTPBearer(), HTTPBearer(), HTTPBearer(), HTTPBearer()

    class Users:
        def current(self, _token: Annotated[Any, Depends(wrapped)]) -> None:
            return None

    users = Users()
    app, sub = FastAPI(), FastAPI()
    included = APIRouter()

    @app.post("/overridden")
    def overridden(_t: Annotated[Any, Depends(scheme)]) -> None: ...

    @app.post("/overridden-parent")
    def overridden_parent(_u: Annotated[Any, Depends(users.current)]) -> None: ...

    @app.post("/custom")
    def custom(_t: Annotated[Any, Depends(_NeverRejects())]) -> None: ...

    @app.post("/kept")
    def kept(_t: Annotated[Any, Depends(HTTPBearer())]) -> None: ...

    @included.post("/routed")
    def in_router(_t: Annotated[Any, Depends(routed)]) -> None: ...

    @sub.post("/inner")
    def inner(_t: Annotated[Any, Depends(mounted)]) -> None: ...

    app.include_router(included)
    app.mount("/sub", sub)
    app.dependency_overrides[scheme] = lambda: None
    app.dependency_overrides[users.current] = lambda: None
    app.dependency_overrides[routed] = lambda: None
    sub.dependency_overrides[mounted] = lambda: None

    found = _authentication(tmp_state_dir, app)

    assert found == {
        "/overridden": "UNKNOWN",
        "/overridden-parent": "UNKNOWN",
        "/custom": "UNKNOWN",
        "/kept": "RESTRICTED",
        "/routed": "UNKNOWN",
        "/sub/inner": "UNKNOWN",
    }


class _AnswersTo(HTTPBearer):
    """Compares equal to ``key``, so FastAPI's override lookup finds ``key`` when it looks this scheme up."""

    def __init__(self, key: object) -> None:
        super().__init__()
        self.key = key

    def __eq__(self, other: object) -> bool:
        return other is self.key

    def __hash__(self) -> int:
        return hash(self.key)


class _StandIn:
    """An override key that compares equal to ``target`` without being it."""

    def __init__(self, target: object) -> None:
        self.target = target

    def __eq__(self, other: object) -> bool:
        return other is self.target

    def __hash__(self) -> int:
        return hash(self.target)


def _scheme_compares_by_value() -> tuple[object, object]:
    def marker() -> None: ...

    return _AnswersTo(marker), marker


def _override_key_compares_by_value() -> tuple[object, object]:
    scheme = HTTPBearer()
    return scheme, _StandIn(scheme)


# new: FastAPI matches an override by equality, so a value that compares by value proves nothing
@pytest.mark.parametrize("build", [_scheme_compares_by_value, _override_key_compares_by_value])
def test_exposure_is_unknown_when_an_override_matches_by_equality(
    tmp_state_dir: Path, build: Callable[[], tuple[Any, object]]
):
    scheme, key = build()
    app = FastAPI()

    @app.post("/equal")
    def equal(_t: Annotated[Any, Depends(scheme)]) -> None: ...

    app.dependency_overrides[cast("Any", key)] = lambda: None
    assert TestClient(app).post("/equal").status_code == 200

    assert _authentication(tmp_state_dir, app) == {"/equal": "UNKNOWN"}


def test_exposure_marks_each_method_of_a_path_against_the_cached_schema(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    # ported: RestApiExposureServiceTests.joinsApplicationRoutesWithDocumentationAndConservativeSecurityEvidence
    app = FastAPI()

    @app.api_route("/items", methods=["GET", "POST"])
    def items_route() -> dict[str, bool]:
        return {"ok": True}

    app.openapi_schema = {"paths": {"/items": {"get": {}}}}
    monkeypatch.setattr(app, "openapi", lambda: pytest.fail("scan must not build the OpenAPI schema"))
    client, _ = _client(tmp_state_dir, app)

    inventory = client.post(f"{API}/scan").json()["exposure"]
    documentation = {item["method"]: item["documentation"] for item in inventory["endpoints"]}

    assert documentation == {"GET": "DOCUMENTED", "POST": "UNDOCUMENTED"}


def _documentation_of_the_only_route(app: FastAPI, tmp_state_dir: Path) -> str:
    client, _ = _client(tmp_state_dir, app)
    [endpoint] = client.post(f"{API}/scan").json()["exposure"]["endpoints"]
    return endpoint["documentation"]


def test_exposure_reads_a_mounted_app_route_from_that_app_s_cached_schema(tmp_state_dir: Path):
    app, mounted = FastAPI(), FastAPI()

    @mounted.get("/items/{item_id}")
    def item_route(item_id: int) -> int:
        return item_id

    app.mount("/api", mounted)
    app.openapi_schema = {"paths": {}}
    mounted.openapi_schema = {"paths": {"/items/{item_id}": {"get": {}}}}

    assert _documentation_of_the_only_route(app, tmp_state_dir) == "DOCUMENTED"


def test_exposure_matches_a_path_converter_route_to_its_schema_path(tmp_state_dir: Path):
    app = FastAPI()

    @app.get("/files/{file_path:path}")
    def file_route(file_path: str) -> str:
        return file_path

    app.openapi_schema = {"paths": {"/files/{file_path}": {"get": {}}}}

    assert _documentation_of_the_only_route(app, tmp_state_dir) == "DOCUMENTED"


@pytest.mark.parametrize(
    ("root_docs", "sub_docs", "listed", "expected", "message"),
    [
        (True, False, True, "UNAVAILABLE", "Documentation is unavailable."),
        (False, True, True, "DOCUMENTED", ""),
        (False, True, False, "UNDOCUMENTED", ""),
    ],
    ids=["sub-app-without-docs", "documented-sub-app", "hidden-route-of-documented-sub-app"],
)
def test_exposure_reads_documentation_state_from_the_mounted_app(
    tmp_state_dir: Path, root_docs: bool, sub_docs: bool, listed: bool, expected: str, message: str
):
    app = FastAPI() if root_docs else FastAPI(openapi_url=None)
    mounted = FastAPI() if sub_docs else FastAPI(openapi_url=None)

    @mounted.get("/items", include_in_schema=listed)
    def items() -> list[int]:
        return []

    app.mount("/api", mounted)
    client, _ = _client(tmp_state_dir, app)

    inventory = client.post(f"{API}/scan").json()["exposure"]

    [endpoint] = inventory["endpoints"]
    assert endpoint["documentation"] == expected
    assert inventory["message"].removeprefix("Authentication is unknown for some endpoints.").strip() == message


@pytest.mark.parametrize("mounted", [Starlette, Router])
def test_exposure_reads_a_mounted_non_fastapi_app_as_serving_no_documentation(
    tmp_state_dir: Path, mounted: type[Starlette] | type[Router]
):
    app = FastAPI()

    def items(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app.mount("/api", mounted(routes=[Route("/items", items)]))

    assert _documentation_of_the_only_route(app, tmp_state_dir) == "UNAVAILABLE"


def test_exposure_scopes_the_documentation_message_when_only_some_endpoints_have_none(tmp_state_dir: Path):
    app = FastAPI()

    @app.get("/pets")
    def pets() -> list[str]:
        return []

    def items(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app.mount("/api", Starlette(routes=[Route("/items", items)]))
    client, _ = _client(tmp_state_dir, app)

    message = client.post(f"{API}/scan").json()["exposure"]["message"]

    assert message.endswith("Documentation is unavailable for some endpoints.")


def test_exposure_reads_a_non_fastapi_root_app_as_serving_no_documentation(tmp_state_dir: Path):
    def items(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(routes=[Route("/items", items)])

    assert _documentation_of_the_only_route(app, tmp_state_dir) == "UNAVAILABLE"


@dataclasses.dataclass(frozen=True)
class _AtMost:
    le: int

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return handler(source) | {"le": self.le}


def test_a_bound_pydantic_enforces_through_a_custom_core_schema_counts():
    app = FastAPI()

    def list_items(limit: Annotated[int, _AtMost(100)] = 10):
        return []

    app.get("/items")(list_items)
    assert TestClient(app).get("/items?limit=101").status_code == 422

    route = next(route for route in FastApiIntrospector(app).api_model().routes if route.path == "/items")

    assert [(bound.name, bound.has_upper_bound) for bound in route.query_param_bounds] == [("limit", True)]


def test_exposure_says_documentation_is_unavailable_for_an_app_with_no_endpoints(tmp_state_dir: Path):
    client, _ = _client(tmp_state_dir, FastAPI(openapi_url=None))

    inventory = client.post(f"{API}/scan").json()["exposure"]

    assert inventory["endpoints"] == []
    assert inventory["message"] == "Documentation is unavailable."


@pytest.mark.parametrize("where", ["include_router", "router", "app"])
def test_exposure_marks_routes_with_inherited_security_dependency_restricted(tmp_state_dir: Path, where: str):
    required = HTTPBearer(auto_error=True)
    router = APIRouter(dependencies=[Depends(required)] if where == "router" else [])
    router.get("/items")(lambda: [])
    app = FastAPI(dependencies=[Depends(required)] if where == "app" else [])
    app.include_router(router, dependencies=[Depends(required)] if where == "include_router" else [])
    client, _ = _client(tmp_state_dir, app)

    inventory = client.post(f"{API}/scan").json()["exposure"]
    [endpoint] = inventory["endpoints"]

    assert endpoint["path"] == "/items"
    assert endpoint["authentication"] == "RESTRICTED"
