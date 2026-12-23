"""A secret-shaped literal in a declared route, router prefix or mount path is masked in every output that shows the
recorded route. A new output is one row in ``OUTPUTS``."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable
from typing import Any, NamedTuple

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from fastapi import APIRouter, FastAPI
from sharpit import install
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
