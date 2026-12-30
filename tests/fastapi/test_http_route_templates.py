"""The ``route`` of an exchange (0.5.0 release council): a template, never a raw value of the request's path."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

from fastapi import APIRouter, FastAPI
from sharpit import install
from sharpit.engine.masking import Exposure, Masker
from sharpit.fastapi.capture_exceptions import route_template

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api/http-exchanges"
ROUTES = f"{API}/routes"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N"
ALPHABETIC = "resetToken" + "Abc"  # reads like a route word: mask_route keeps it
PLAIN_SEGMENT = "items"


def _sub_app() -> FastAPI:
    sub = FastAPI()
    sub.get(f"/{PLAIN_SEGMENT}/{{i}}")(lambda i: {})
    return sub


def _mounted(path: str, sub: Any) -> tuple[FastAPI, TestClient]:
    app = FastAPI()
    app.router.routes.append(Mount(path, app=sub))
    install(app, enabled="ON", show_banner=False, mcp_enabled="ON")
    return app, TestClient(app, base_url="http://localhost", client=LOCAL)


def _route_row(client: TestClient) -> dict[str, Any]:
    rows = client.get(API).json()["exchanges"]
    return rows[0]


def _behind_asgi(mount: Mount) -> Any:
    """A Mount no route table leads to: its app sits behind a plain ASGI callable, which has no ``routes``."""
    inner = Starlette(routes=[mount])

    async def wrapper(scope: Any, receive: Any, send: Any) -> None:
        await inner(scope, receive, send)

    return wrapper


@pytest.mark.parametrize("value", [JWT, ALPHABETIC], ids=["jwt", "alphabetic"])
def test_a_mount_parameter_is_its_template_in_the_row(value: str) -> None:
    _, client = _mounted("/share/{tok}", _sub_app())

    assert client.get(f"/share/{value}/items/1").status_code == 200

    row = _route_row(client)
    assert (row["route"], row["routeSource"]) == ("/share/{tok}/items/{i}", "FRAMEWORK_TEMPLATE")


@pytest.mark.parametrize("value", [JWT, ALPHABETIC], ids=["jwt", "alphabetic"])
def test_a_mount_parameter_never_reaches_the_routes_report(value: str) -> None:
    _, client = _mounted("/share/{tok}", _sub_app())
    client.get(f"/share/{value}/items/1")

    report = client.get(ROUTES).json()

    assert value not in json.dumps(report), "the route, and the row id built from it"
    assert [r["id"] for r in report["routes"]] == ["GET /share/{tok}/items/{i}"]


def test_a_mount_parameter_shadowed_by_the_route_is_still_its_template() -> None:
    # the route's {i} overwrites the mount's in path_params, so the mount's value is not there to be found
    _, client = _mounted("/t/{i}", _sub_app())

    client.get(f"/t/{ALPHABETIC}/items/1")

    assert _route_row(client)["route"] == "/t/{i}/items/{i}"


def test_nested_mounts_keep_every_template() -> None:
    middle = FastAPI()
    middle.router.routes.append(Mount("/in/{inner}", app=_sub_app()))
    _, client = _mounted("/out/{outer}", middle)

    client.get(f"/out/{ALPHABETIC}/in/{JWT}/items/1")

    assert _route_row(client)["route"] == "/out/{outer}/in/{inner}/items/{i}"


def test_a_literal_mount_keeps_its_prefix() -> None:
    _, client = _mounted("/sub", _sub_app())

    client.get("/sub/items/1")

    row = _route_row(client)
    assert (row["route"], row["routeSource"]) == ("/sub/items/{i}", "FRAMEWORK_TEMPLATE")


def test_a_mount_the_walk_cannot_reach_falls_back_to_the_masked_path() -> None:
    _, client = _mounted("/wrapped", _behind_asgi(Mount("/deep/{tok}", app=_sub_app())))

    client.get(f"/wrapped/deep/{JWT}/items/1")

    assert JWT not in _route_row(client)["route"]


def test_a_mount_the_walk_cannot_reach_is_labelled_as_the_masked_path() -> None:
    _, client = _mounted("/wrapped", _behind_asgi(Mount("/deep", app=_sub_app())))

    client.get("/wrapped/deep/items/1")

    row = _route_row(client)
    assert (row["route"], row["routeSource"]) == ("/wrapped/deep/items/{value}", "MASKED_PATH")


def test_a_root_path_from_the_server_is_not_part_of_the_route() -> None:
    app = FastAPI(root_path="/behind-proxy")
    app.get("/pets/{pet_id}")(lambda pet_id: {})
    install(app, enabled="ON", show_banner=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)

    client.get("/pets/7")

    row = _route_row_of(client)
    assert (row["route"], row["routeSource"]) == ("/pets/{pet_id}", "FRAMEWORK_TEMPLATE")


def _route_row_of(client: TestClient) -> dict[str, Any]:
    return client.get(f"/behind-proxy{API}").json()["exchanges"][0]


def test_an_include_router_prefix_is_never_lost() -> None:
    router = APIRouter()
    router.get("/items/{i}")(lambda i: {})
    app = FastAPI()
    app.include_router(router, prefix="/api")
    install(app, enabled="ON", show_banner=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)

    client.get("/api/items/12345")

    row = _route_row(client)
    assert row["route"].startswith("/api/items/"), "a template that does not match the path is not the route"
    assert "12345" not in row["route"]


def test_an_include_router_prefix_under_a_mount_is_never_lost() -> None:
    router = APIRouter()
    router.get("/items/{i}")(lambda i: {})
    sub = FastAPI()
    sub.include_router(router, prefix="/catalog")  # a word: mask_route keeps it, as it does not keep v1
    _, client = _mounted("/sub", sub)

    client.get("/sub/catalog/items/12345")

    row = _route_row(client)
    assert row["route"].startswith("/sub/catalog/items/")
    assert "12345" not in row["route"]


@pytest.mark.parametrize(
    ("path", "route"),
    [
        ("/api/items/12345", "/api/items/{i}"),
        ("/acme/shop/v1/items/12345", "/{tenant}/shop/v1/items/{i}"),
        ("/sub/catalog/items/12345", "/sub/catalog/items/{i}"),
    ],
    ids=["include", "nested-include", "include-under-mount"],
)
def test_an_included_route_is_its_full_template(path: str, route: str) -> None:
    items, shop = APIRouter(), APIRouter()
    items.get("/items/{i}")(lambda i: {})
    shop.include_router(items, prefix="/v1")
    app, sub = FastAPI(), FastAPI()
    app.include_router(items, prefix="/api")
    app.include_router(shop, prefix="/{tenant}/shop")
    sub.include_router(items, prefix="/catalog")
    app.mount("/sub", sub)
    install(app, enabled="ON", show_banner=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)

    client.get(path)

    row = _route_row(client)
    assert (row["route"], row["routeSource"]) == (route, "FRAMEWORK_TEMPLATE")


def test_a_context_of_another_route_does_not_name_the_route() -> None:
    route, other = Route("/items/{i}", lambda _: None), Route("/items/{i}", lambda _: None)
    foreign = SimpleNamespace(original_route=other, path="/{anything}/{i}")
    state = {"effective_route_context": foreign}
    scope = {"path": "/items/7", "root_path": "", "method": "GET", "route": route, "fastapi": state}

    assert route_template(scope, "", FastAPI(), Masker(Exposure.MASKED, True)) == "/items/{i}"


@pytest.mark.parametrize(
    ("declared", "method", "expected"),
    [
        (["PURGE"], "PURGE", "/items/{i}"),
        (["PURGE"], "VERB1", None),
        (None, "VERB1", None),
        (None, "GET", "/items/{i}"),
        (["GET"], "HEAD", "/items/{i}"),
        (["GET"], "OPTIONS", "/items/{i}"),
        (["GET"], "get", None),
    ],
)
def test_a_method_no_one_declared_has_no_template(
    declared: list[str] | None, method: str, expected: str | None
) -> None:
    route = Route("/items/{i}", lambda _: None)
    route.methods = None if declared is None else set(declared)  # None: an ASGI endpoint, which answers any method
    scope = {"path": "/items/7", "root_path": "", "method": method, "route": route}

    assert route_template(scope, "", FastAPI(), Masker(Exposure.MASKED, True)) == expected


def test_a_plain_starlette_route_shows_no_raw_value() -> None:
    # Starlette 1.x sets scope["route"] itself, older ones do not: either answer is safe, neither is the raw path
    async def endpoint(_: Any) -> PlainTextResponse:
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/owners/{owner}", endpoint)])
    install(app, enabled="ON", show_banner=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)

    client.get("/owners/123")

    assert "123" not in _route_row(client)["route"]


def _named_segments() -> TestClient:
    app = FastAPI()
    app.get("/by/{part}")(lambda part: {})
    app.get("/lake/api_key={n:int}")(lambda n: {})
    app.get("/lake/api_key={name}")(lambda name: {})
    install(app, enabled="ON", show_banner=False)
    client = TestClient(app, base_url="http://localhost", client=LOCAL)
    for path in ("/by/author=bob", "/by/author=eve", "/by/partition_key=5", "/lake/api_key=5", "/lake/api_key=bob"):
        client.get(path)
    return client


@pytest.mark.parametrize("text", ["author=bob", "partition_key=5"])
def test_the_exchange_filter_finds_an_ordinary_named_segment(text: str) -> None:
    rows = _named_segments().get(API, params={"q": text}).json()["exchanges"]

    assert [row["path"] for row in rows] == [f"/by/{text}"]


@pytest.mark.parametrize("text", ["author=bob", "partition_key=5"])
def test_the_activity_filter_finds_an_ordinary_named_segment(text: str) -> None:
    entries = _named_segments().get("/sharpit/api/activity", params={"q": text}).json()["entries"]

    assert [entry["type"] for entry in entries] == ["REQUEST"]


def test_routes_that_differ_after_a_sensitive_name_stay_apart() -> None:
    rows = _named_segments().get(API, params={"q": "/lake/"}).json()["exchanges"]

    assert {row["route"] for row in rows} == {"/lake/api_key={n:int}", "/lake/api_key={name}"}
