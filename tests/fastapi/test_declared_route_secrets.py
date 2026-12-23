"""A secret-shaped literal in a declared route, router prefix or mount path is masked in every output that shows the
route: ``OUTPUTS`` for a recorded one, ``DECLARED`` for the route table. A new output is one row there."""

from __future__ import annotations

import functools
import json
import logging
import secrets
from collections.abc import Callable
from typing import Any, NamedTuple

import pytest
from fastapi.security import HTTPBearer
from fastapi.testclient import TestClient
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from fastapi import APIRouter, FastAPI, Security
from sharpit import install
from sharpit.engine.collectors.mappings import mappings_flat
from sharpit.engine.collectors.overview import overview_dto
from sharpit.engine.masking import MASK, Exposure, Masker
from sharpit.fastapi.capture_exceptions import route_template
from sharpit.fastapi.handle import SharpitHandle

API = "/sharpit/api"
SECRET = "AKIA" + secrets.token_hex(8).upper()
TEMPLATE = "/items/{item}"  # the part of the route that stays readable
SHOWN = f"/k/{MASK}{TEMPLATE}"
KINDS = ["direct", "include", "mount"]


class Console(NamedTuple):
    client: TestClient
    handle: SharpitHandle

    def get(self, path: str) -> str:
        return self.client.get(API + path).text

    def group(self) -> str:
        groups = self.client.get(f"{API}/exceptions").json()["groups"]
        return next(g["id"] for g in groups if "RequestValidationError" in g["exceptionClassName"])

    def request(self) -> str:
        return self.client.get(f"{API}/http-exchanges").json()["exchanges"][0]["requestId"]

    def cli(self, tool: str, **arguments: str) -> str:
        return self.client.post(f"{API}/cli/tools/{tool}", json=arguments).text

    def mcp(self, tool: str, **arguments: str) -> str:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        return json.dumps(self.client.post(f"{API}/mcp", json=call).json()["result"]["structuredContent"])

    def totals(self) -> str:
        journal = self.handle.context.capture.journal
        assert journal is not None
        return repr(journal.route_totals())


def _add(app: FastAPI, kind: str, secret: str) -> None:
    def items(item: int) -> None:
        if item == 13:
            raise RuntimeError("no such item")

    router = APIRouter()
    router.get("/items/{item}")(items)
    if kind == "direct":
        app.get(f"/k/{secret}/items/{{item}}")(items)
    elif kind == "include":
        app.include_router(router, prefix=f"/k/{secret}")
    else:  # a router: the validation error of a mounted application stays in that application
        app.mount(f"/k/{secret}", router)


def _console(kind: str, *paths: str, **options: Any) -> Console:
    app = FastAPI()
    _add(app, kind, SECRET)
    options = {"mcp_enabled": "ON", "cli_enabled": "ON", **options}
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, **options)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    for item in paths:
        client.get(f"/k/{SECRET}/items/{item}")
    return Console(client, handle)


OUTPUTS: dict[str, Callable[[Console], str]] = {
    "http-exchanges": lambda c: c.get("/http-exchanges"),
    "http-exchanges-routes": lambda c: c.get("/http-exchanges/routes"),
    "exceptions": lambda c: c.get("/exceptions"),
    "exception-detail": lambda c: c.get(f"/exceptions/{c.group()}"),
    "live-activity": lambda c: c.get("/activity"),
    "request-profile": lambda c: c.get(f"/activity/request/{c.request()}"),
    "request-journal": lambda c: c.get(f"/activity/request/{c.request()}/journal"),
    "runtime-insights": lambda c: c.get("/runtime-insights"),
    "route-totals": lambda c: c.totals(),
    "mcp-http-exchanges": lambda c: c.mcp("get_http_exchanges"),
    "mcp-http-routes": lambda c: c.mcp("get_http_routes"),
    "mcp-exceptions": lambda c: c.mcp("get_exceptions"),
    "mcp-exception-detail": lambda c: c.mcp("get_exception_detail", id=c.group()),
    "mcp-live-activity": lambda c: c.mcp("get_live_activity"),
    "mcp-request-profile": lambda c: c.mcp("get_request_profile", id=c.request()),
    "mcp-runtime-insights": lambda c: c.mcp("get_runtime_insights"),
    "cli-http-exchanges": lambda c: c.cli("get_http_exchanges"),
    "cli-http-routes": lambda c: c.cli("get_http_routes"),
    "cli-exceptions": lambda c: c.cli("get_exceptions"),
    "cli-exception-detail": lambda c: c.cli("get_exception_detail", id=c.group()),
    "cli-live-activity": lambda c: c.cli("get_live_activity"),
    "cli-request-profile": lambda c: c.cli("get_request_profile", id=c.request()),
    "cli-runtime-insights": lambda c: c.cli("get_runtime_insights"),
}
WITHOUT_JOURNAL = ["live-activity", "mcp-live-activity", "cli-live-activity"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("output", "journal"),
    [*((name, True) for name in OUTPUTS), *((name, False) for name in WITHOUT_JOURNAL)],
    ids=[*OUTPUTS, *(f"{name}-without-journal" for name in WITHOUT_JOURNAL)],
)
def test_a_secret_in_a_declared_route_is_masked(output: str, journal: bool, kind: str) -> None:
    console = _console(kind, "13", "1", "x", runtime_journal_enabled=journal)

    text = OUTPUTS[output](console)

    assert SECRET not in text
    assert TEMPLATE in text, "the output does not show the route: the check above proves nothing"


@pytest.mark.parametrize("kind", KINDS)
def test_a_secret_in_a_declared_route_is_not_logged(kind: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(1, logger="sharpit"):
        _console(kind, "13", "1", "x")
        logging.getLogger("sharpit").debug("the end")

    logged = [record.getMessage() for record in caplog.records if record.name.startswith("sharpit")]
    assert SECRET not in "\n".join(logged)
    assert logged[-1] == "the end"


@pytest.mark.parametrize("kind", KINDS)
def test_routes_that_differ_only_in_the_secret_share_a_row(kind: str) -> None:
    console, other = _console(kind, "1"), "AKIA" + secrets.token_hex(8).upper()
    app = console.client.app
    assert isinstance(app, FastAPI)
    _add(app, kind, other)
    console.client.get(f"/k/{other}/items/1")

    rows = console.client.get(f"{API}/http-exchanges/routes").json()["routes"]
    assert [row["id"] for row in rows] == [f"GET {SHOWN}"]
    journal = console.handle.context.capture.journal
    assert journal is not None
    assert [(row.route, row.requests) for row in journal.route_totals().routes] == [(f"GET {SHOWN}", 2)]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("options", [{"expose_values": "FULL"}, {"mask_secrets": False}], ids=["full", "unmasked"])
def test_a_declared_route_is_shown_whole_where_the_path_is(kind: str, options: dict[str, Any]) -> None:
    row = _console(kind, "1", **options).client.get(f"{API}/http-exchanges").json()["exchanges"][0]

    assert row["path"] == f"/k/{SECRET}/items/1"
    assert row["route"] == f"/k/{SECRET}/items/{{item}}"


@pytest.mark.parametrize("exposure", list(Exposure))
@pytest.mark.parametrize(
    "template", ["/", "/items/{item_id}", "/reset/{token}", "/password/{api_key}/x", "/files/{file_path:path}"]
)
def test_an_ordinary_template_is_unchanged(template: str, exposure: Exposure) -> None:
    path = template.replace("{", "").replace("}", "").replace(":path", "")
    scope = {"path": path, "root_path": "", "method": "GET", "route": Route(template, lambda _: None)}

    assert route_template(scope, "", FastAPI(), Masker(exposure, True)) == template


# The screens that list the declared route table itself, or quote a route of it: no request is needed to fill them.
FORMS = {"segment": (SECRET, MASK), "matrix": (f"x;sid={SECRET[4:]}", f"x;sid={MASK}")}
MOUNTED = {"fastapi-security", "mcp-fastapi-security", "cli-fastapi-security", "error-contract", "pentest-scan"}


class Refused(Exception):
    pass


def _declared(kind: str, *segments: str) -> FastAPI:
    """An application whose routes sit under ``/k/<segment>`` and give every advisor something to quote."""

    async def refuse(_request: Any, _exc: Exception) -> PlainTextResponse:
        return PlainTextResponse("refused", 418)

    def read(item: int) -> None:
        pass

    app = FastAPI()
    for segment in segments:
        prefix = f"/k/{segment}"
        target = FastAPI() if kind == "mount" else APIRouter()
        base = prefix if kind == "direct" else ""
        target.get(f"{base}/items/{{item}}")(read)
        target.get(f"{base}/unreached/{{item}}/")(read)  # REST API advisor: a trailing slash
        target.post(f"{base}/mcp")(read)  # Security advisor: an unauthenticated AI tool endpoint
        target.get(f"{base}/partial")(functools.partial(read, 1))  # FastAPI advisor: a handler it cannot analyse
        target.get(f"{base}/metrics")(read)  # Pentesting, on a mount: metrics without authentication
        if isinstance(target, FastAPI):
            target.add_exception_handler(Refused, refuse)
            target.add_middleware(
                CORSMiddleware, allow_origins=["*"], allow_credentials=True
            )  # Security: named by mount
            app.mount(prefix, target)
        else:
            app.include_router(target, prefix="" if kind == "direct" else prefix)
    return app


def _declared_console(app: FastAPI, **options: Any) -> Console:
    options = {
        "mcp_enabled": "ON",
        "cli_enabled": "ON",
        "app_package": "json",
        **options,
    }  # a small package, for the scans that read source
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, **options)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    return Console(client, handle)


DECLARED: dict[str, Callable[[Console, str], str]] = {
    "mappings": lambda c, _: c.get("/mappings/flat"),
    "mcp-mappings": lambda c, _: c.mcp("get_mappings"),
    "cli-mappings": lambda c, _: c.cli("get_mappings"),
    "security-endpoints": lambda c, _: c.get("/fastapi-security/endpoints"),
    "security-explain": lambda c, path: (
        c.client.get(f"{API}/fastapi-security/explain", params={"path": f"{path}/items/1"}).text
    ),
    "fastapi-security": lambda c, _: c.get("/fastapi-security"),
    "mcp-fastapi-security": lambda c, _: c.mcp("get_fastapi_security"),
    "cli-fastapi-security": lambda c, _: c.cli("get_fastapi_security"),
    "error-contract": lambda c, _: c.get("/rest-api/error-contract"),
    "rest-api-scan": lambda c, _: c.client.post(f"{API}/rest-api/scan").text,
    "rest-api": lambda c, _: c.get("/rest-api"),
    "mcp-rest-api": lambda c, _: c.mcp("get_rest_api_report"),
    "cli-rest-api": lambda c, _: c.cli("get_rest_api_report"),
    "security-scan": lambda c, _: c.client.post(f"{API}/security/scan").text,
    "mcp-security": lambda c, _: c.mcp("get_security_report"),
    "cli-security": lambda c, _: c.cli("get_security_report"),
    "fastapi-scan": lambda c, _: c.client.post(f"{API}/fastapi/scan").text,
    "mcp-fastapi": lambda c, _: c.mcp("get_fastapi_report"),
    "cli-fastapi": lambda c, _: c.cli("get_fastapi_report"),
    "pentest-scan": lambda c, _: c.client.post(f"{API}/pentesting/scan").text,
    "runtime-insights": lambda c, _: c.get("/runtime-insights"),
    "mcp-runtime-insights": lambda c, _: c.mcp("get_runtime_insights"),
    "cli-runtime-insights": lambda c, _: c.cli("get_runtime_insights"),
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("kind", KINDS)
def test_no_screen_shows_a_secret_of_the_route_table(kind: str, form: str) -> None:
    segment, masked = FORMS[form]
    console = _declared_console(_declared(kind, segment))
    console.client.get(f"/k/{segment}/items/1")

    texts = {
        name: read(console, f"/k/{segment}")
        for name, read in DECLARED.items()
        if kind == "mount" or name not in MOUNTED
    }

    assert [name for name, text in texts.items() if SECRET[4:] in text] == []
    assert [name for name, text in texts.items() if f"/k/{masked}" not in text] == [], "the route is not shown"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_search_cannot_confirm_a_secret_of_the_route_table(kind: str, form: str) -> None:
    console = _declared_console(_declared(kind, FORMS[form][0]))

    def matched(query: str) -> int:
        return console.client.get(f"{API}/mappings/flat", params={"q": query}).json()["page"]["matched"]

    assert [matched(SECRET[4:end]) for end in (8, 12, len(SECRET))] == [0, 0, 0]
    assert matched(f"/k/{FORMS[form][1]}/items") == 1


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("kind", KINDS)
def test_the_masked_template_joins_the_screens(kind: str, form: str) -> None:
    segment, masked = FORMS[form]
    console = _declared_console(_declared(kind, segment))
    path, shown = f"/k/{segment}/items/1", f"/k/{masked}{TEMPLATE}"
    console.client.get(path)

    explained = console.client.get(f"{API}/fastapi-security/explain", params={"path": path}).json()
    joined = explained["pattern"] == shown  # matched on the real path, shown masked; a failure never prints the secret
    assert joined, "the explained route is not the listed one"
    listed = {
        "mappings": [r["pattern"] for r in json.loads(console.get("/mappings/flat"))["mappings"]],
        "endpoints": [r["pattern"] for r in json.loads(console.get("/fastapi-security/endpoints"))["endpoints"]],
        "exchanges": [r["route"] for r in json.loads(console.get("/http-exchanges"))["exchanges"]],
    }
    assert [name for name, routes in listed.items() if shown not in routes] == []
    unreached = json.loads(console.get("/runtime-insights"))["notExercised"]
    assert f"GET {shown}" not in unreached, "the reached route is listed as not reached"
    assert f"GET /k/{masked}/unreached/{{item}}/" in unreached


@pytest.mark.parametrize("kind", KINDS)
def test_routes_that_differ_only_in_the_secret_are_not_ambiguous_mappings(kind: str) -> None:
    app = _declared(kind, SECRET, "AKIA" + secrets.token_hex(8).upper())

    report = _declared_console(app).client.post(f"{API}/rest-api/scan").json()

    assert report["handlersAnalyzed"] == 10
    assert [r["id"] for r in report["results"] if r["id"] == "RAPI-MAP-002"] == []
    assert [e["path"] for e in report["exposure"]["endpoints"]].count(SHOWN) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_a_masked_route_is_still_found_in_the_cached_schema(kind: str) -> None:
    console = _declared_console(_declared(kind, SECRET))
    console.client.get(f"/k/{SECRET}/openapi.json" if kind == "mount" else "/openapi.json")

    endpoints = console.client.post(f"{API}/rest-api/scan").json()["exposure"]["endpoints"]

    assert [e["documentation"] for e in endpoints if e["path"] == SHOWN] == ["DOCUMENTED"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("options", [{"expose_values": "FULL"}, {"mask_secrets": False}], ids=["full", "unmasked"])
def test_the_route_table_is_shown_whole_where_paths_are(kind: str, options: dict[str, Any]) -> None:
    console = _declared_console(_declared(kind, SECRET), **options)

    patterns = [r["pattern"] for r in json.loads(console.get("/mappings/flat"))["mappings"]]
    assert f"/k/{SECRET}{TEMPLATE}" in patterns


@pytest.mark.parametrize("exposure", list(Exposure))
def test_an_ordinary_route_table_is_unchanged(exposure: Exposure) -> None:
    templates = ["/items/{item}", "/reset/{token}", "/password/{api_key}/x", "/files/{file_path:path}"]
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    for template in templates:
        app.get(template)(lambda: None)
    console = _declared_console(app, expose_values=exposure.value)

    for path, rows in (("/mappings/flat", "mappings"), ("/fastapi-security/endpoints", "endpoints")):
        assert [r["pattern"] for r in json.loads(console.get(path))[rows]] == sorted(templates)


def test_a_secret_in_the_root_path_is_masked_and_not_searchable() -> None:
    app = FastAPI(root_path=f"/k/{SECRET}")
    context = _declared_console(app).handle.context

    shown = {
        "mappings": mappings_flat(context, None, None, None)["basePath"],
        "overview": overview_dto(context, {"app_root_path": f"/k/{SECRET}"})["contextPath"],
    }
    assert [name for name, path in shown.items() if path != f"/k/{MASK}"] == []
    assert mappings_flat(context, SECRET, None, None)["page"]["matched"] == 0


# --- the address of the API documentation -----------------------------------------------------------------------------

SURFACES: dict[str, Callable[[Console], str]] = {
    "rest": lambda c: c.get("/overview"),
    "mcp": lambda c: c.mcp("get_overview"),
    "cli": lambda c: c.cli("get_overview"),
}
SECRET_LINKS = {
    "segment": f"/k/{SECRET}/docs",
    "matrix": f"/docs;password={SECRET}",
    "pair": f"/docs/token={SECRET}",
    "query": f"/docs?token={SECRET}",
}


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY"])
@pytest.mark.parametrize("link", SECRET_LINKS)
def test_a_documentation_address_with_a_secret_is_not_given(link: str, exposure: str, surface: str) -> None:
    app = FastAPI(docs_url=SECRET_LINKS[link], openapi_url=f"/k/{SECRET}/openapi.json")
    text = SURFACES[surface](_declared_console(app, expose_values=exposure))

    assert '"openApiUrl"' in text, "the output has no such field: the check below proves nothing"
    hidden = SECRET not in text  # a failure never prints the secret
    assert hidden


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY"])
def test_a_documentation_address_with_a_value_only_its_name_gives_away_is_not_given(exposure: str) -> None:
    value = secrets.token_hex(12)
    hidden = value not in _declared_console(FastAPI(docs_url=f"/docs/token={value}"), expose_values=exposure).get(
        "/overview"
    )

    assert hidden


@pytest.mark.parametrize(("exposure", "given"), [("MASKED", "/docs;v=beta"), ("METADATA_ONLY", None)])
def test_a_matrix_value_of_the_documentation_address_is_withheld_as_in_a_path(exposure: str, given: str | None) -> None:
    console = _declared_console(FastAPI(docs_url="/docs;v=beta"), expose_values=exposure)

    assert json.loads(console.get("/overview"))["openApiUrl"] == given


def test_a_documentation_address_with_a_secret_is_null() -> None:
    console = _declared_console(FastAPI(docs_url=SECRET_LINKS["segment"]))

    given = json.loads(console.get("/overview"))["openApiUrl"] is not None
    assert not given


@pytest.mark.parametrize("exposure", list(Exposure))
@pytest.mark.parametrize("url", ["/docs", "/auth/token/docs", "/api-key/docs"])
def test_an_ordinary_documentation_address_is_unchanged(url: str, exposure: Exposure) -> None:
    console = _declared_console(FastAPI(docs_url=url), expose_values=exposure.value)

    assert json.loads(console.get("/overview"))["openApiUrl"] == url


@pytest.mark.parametrize("options", [{"expose_values": "FULL"}, {"mask_secrets": False}], ids=["full", "unmasked"])
def test_the_documentation_address_is_shown_whole_where_paths_are(options: dict[str, Any]) -> None:
    console = _declared_console(FastAPI(docs_url=SECRET_LINKS["segment"]), **options)

    assert json.loads(console.get("/overview"))["openApiUrl"] == SECRET_LINKS["segment"]


def test_a_secret_in_the_schema_address_is_masked_in_the_security_scan() -> None:
    app = FastAPI(openapi_url=f"/k/{SECRET}/openapi.json")
    app.get("/items", dependencies=[Security(HTTPBearer())])(lambda: None)
    text = _declared_console(app).client.post(f"{API}/security/scan").text

    assert f"The OpenAPI schema at {MASK} is public" in text, (
        "the scan does not name the schema: the check below proves nothing"
    )
    hidden = SECRET not in text
    assert hidden
