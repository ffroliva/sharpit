"""Declared route exercise coverage over real HTTP capture."""

import pytest
from fastapi.testclient import TestClient

from fastapi import APIRouter, FastAPI, HTTPException
from sharpit import install
from sharpit.cli.render import render
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.collectors.insights.service import owner_digest
from sharpit.fastapi.capture import CAPTURE_TOO_LATE_REASON

API = "/sharpit/api/runtime-insights"


def test_a_route_nobody_called_is_listed_and_a_called_one_is_not():
    app = FastAPI()

    @app.get("/called/{item_id}")
    @app.get("/uncalled")
    def endpoint(item_id: str = ""):
        return item_id

    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/called/7").status_code == 200
        assert client.get(API).json()["notExercised"] == ["GET /uncalled"]


def test_a_too_late_install_lists_no_route_and_names_the_install_order():
    app = FastAPI()
    app.add_api_route("/called", lambda: {})
    app.middleware_stack = app.build_middleware_stack()
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/called").status_code == 200
        assert client.get("/called").status_code == 200
        report = client.get(API).json()
        assert report["notExercised"] == []
        assert f"{CAPTURE_TOO_LATE_REASON}, so the routes no request reached are not listed." in report["limitations"]


def test_a_called_plain_starlette_route_is_omitted_and_counted_while_an_uncalled_fastapi_route_is_listed():
    app = FastAPI()
    app.add_route(
        "/plain/{name}", lambda request: __import__("starlette.responses", fromlist=["JSONResponse"]).JSONResponse({})
    )
    app.add_api_route("/uncalled", lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/plain/a").status_code == 200
        report = client.get(API).json()
        assert report["notExercised"] == ["GET /uncalled"]
        assert (
            "1 declared HTTP route is left out because its captured route template is not available."
            in report["limitations"]
        )


def _opaque_asgi(scope, receive, send):
    from starlette.responses import PlainTextResponse

    return PlainTextResponse("ok")(scope, receive, send)


@pytest.mark.parametrize(
    "traffic", ["cors-preflight", "static-file", "redirect-slashes", "plain-route", "opaque-mount"]
)
def test_template_less_traffic_outside_declared_fastapi_routes_keeps_the_list(traffic, tmp_path):
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.staticfiles import StaticFiles

    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    app.add_middleware(CORSMiddleware, allow_origins=["http://example.com"], allow_methods=["*"])
    (tmp_path / "a.txt").write_text("a")
    app.mount("/static", StaticFiles(directory=tmp_path))
    app.mount("/opaque", _opaque_asgi)
    app.add_route("/metrics", lambda request: PlainTextResponse(""))
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        if traffic == "cors-preflight":
            headers = {"Origin": "http://example.com", "Access-Control-Request-Method": "GET"}
            assert client.options("/uncalled", headers=headers).status_code == 200
        elif traffic == "static-file":
            assert client.get("/static/a.txt").status_code == 200
        elif traffic == "redirect-slashes":
            assert client.get("/uncalled/", follow_redirects=False).status_code == 307
        elif traffic == "plain-route":
            assert client.get("/metrics").status_code == 200
        else:
            assert client.get("/opaque/x").status_code == 200
        assert client.get(API).json()["notExercised"] == ["GET /uncalled"]


def test_included_router_and_mounted_fastapi_routes_match_their_labels():
    app = FastAPI()
    router = APIRouter()
    router.add_api_route("/items/{id:int}", lambda id: {})
    app.include_router(router, prefix="/api")
    sub = FastAPI()
    sub.add_api_route("/child/{name}", lambda name: {})
    app.mount("/sub", sub)
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/items/7").status_code == 200
        assert client.get("/sub/child/a").status_code == 200
        assert client.get(API).json()["notExercised"] == []


def test_a_mounted_starlette_subapp_route_is_left_out_with_a_limitation():
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    app = FastAPI()
    app.mount("/sub", Starlette(routes=[Route("/child/{name}", lambda request: JSONResponse({}))]))
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/sub/child/a").status_code == 200
        report = client.get(API).json()
        assert report["notExercised"] == []
        assert any("route template is not available" in text for text in report["limitations"])


def test_a_request_path_never_appears_in_not_exercised():
    app = FastAPI()
    app.add_api_route("/declared", lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/not-declared/private-token-123").status_code == 404
        assert client.get(API).json()["notExercised"] == ["GET /declared"]


def test_a_low_footprint_transition_refuses_even_after_resume():
    from sharpit.engine.lowfootprint import LowFootprintService
    from sharpit.fastapi.capture import HOOK_CAPTURE_MIDDLEWARE

    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        ctx = handle.context
        ctx.capture.wiring.suspend_hook(HOOK_CAPTURE_MIDDLEWARE)
        assert client.get("/uncalled").status_code == 200
        ctx.capture.wiring.resume_hook(HOOK_CAPTURE_MIDDLEWARE)
        report = client.get(API).json()
        assert report["notExercised"] == []
        assert any("HTTP recording was suspended" in text for text in report["limitations"])
        control = LowFootprintService(ctx.capture.hooks)
        control.suspend()
        control.resume()
        assert client.get(API).json()["notExercised"] == []


def test_the_mcp_tool_returns_the_same_unexercised_routes():
    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_runtime_insights"}}
        result = client.post("/sharpit/api/mcp", json=call).json()["result"]["structuredContent"]
        assert result["notExercised"] == client.get(API).json()["notExercised"]
        assert result["notExercised"] == ["GET /uncalled"]


@pytest.mark.parametrize("surface", ["http", "mcp"])
def test_declared_secret_route_labels_are_masked_in_http_and_mcp_output(surface):
    secret = "AKIAIOSFODNN7EXAMPLE"
    app = FastAPI()
    app.add_api_route("/k/" + secret, lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        if surface == "http":
            response = client.get(API)
            body = response.json()
        else:
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_runtime_insights"}}
            response = client.post("/sharpit/api/mcp", json=call)
            body = response.json()["result"]["structuredContent"]
        assert secret not in response.text
        assert body["notExercised"] == ["GET /k/******"]


HTTP_DROPPED = (
    "The http source dropped completion events, so declared routes absent from its counts "
    "cannot be classified as not exercised."
)


@pytest.mark.parametrize("hook", ["http_event", "new_request_id"])
def test_a_request_lost_to_a_capture_failure_refuses_classification(hook, monkeypatch):
    import sharpit.fastapi.capture as capture

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    app.add_api_route("/called", lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        monkeypatch.setattr(capture, hook, broken)
        assert client.get("/called").status_code == 200
        monkeypatch.undo()
        report = client.get(API).json()
        assert report["notExercised"] == []
        assert HTTP_DROPPED in report["limitations"]


def test_a_request_passed_through_after_a_probe_strip_failure_refuses_classification():
    import asyncio

    class Unreadable(dict):
        def get(self, *args, **kwargs):
            raise RuntimeError("boom")

    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    app.add_api_route("/called", lambda: {})
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": "/called", "raw_path": b"/called", "root_path": "", "query_string": b"", "headers": [],
            "client": ("127.0.0.1", 50000), "server": ("localhost", 80), "extensions": Unreadable(state=1),
        }  # fmt: skip
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(app(scope, receive, send))
        assert sent[0]["status"] == 200
        report = client.get(API).json()
        assert report["notExercised"] == []
        assert HTTP_DROPPED in report["limitations"]


class CountedOnly(RequestSampler):
    """Records no request in full."""

    def sample(self, method, path):
        return False


@pytest.mark.parametrize("sampled", [True, False], ids=["recorded", "only-counted"])
def test_a_called_route_is_exercised_whether_its_request_was_recorded_or_only_counted(sampled):
    app = FastAPI()
    router = APIRouter()
    router.add_api_route("/items/{id:int}", lambda id: {})
    app.include_router(router, prefix="/api")
    app.add_api_route("/uncalled", lambda: {})
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    if not sampled:
        handle.context.capture.journal.sampler = CountedOnly(SamplingSettings())
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/items/7").status_code == 200
        report = client.get(API).json()
    assert report["window"]["requests"] == int(sampled)
    assert report["window"]["unsampledRequests"] == int(not sampled)
    assert report["notExercised"] == ["GET /uncalled"]
    assert report["exercisedOwnerCounts"] == {owner_digest("GET /api/items/{id:int}"): 1}


class _CopiesScope:
    """Hands the application a copy of the scope: what the router writes into it never reaches the capture."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(dict(scope), receive, send)


class _AnswersFirst(_CopiesScope):
    async def __call__(self, scope, receive, send):
        from starlette.responses import PlainTextResponse

        early = scope["type"] == "http" and scope["path"].startswith("/items")
        await (PlainTextResponse("", 404) if early else self.app)(scope, receive, send)


def _items(middleware=None):
    app = FastAPI()

    @app.get("/items/{item}")
    def missing(item: str):
        raise HTTPException(404)

    if middleware:
        app.add_middleware(middleware)
    return app


def _with_mount(path, mounted):
    app = _items()
    app.mount(path, mounted)
    return app


LIMITED = "1 request without a matched route has no recorded event left"


@pytest.mark.parametrize("sampled", [True, False], ids=["evicted", "only-counted"])
@pytest.mark.parametrize(
    ("make", "path", "listed", "doubt"),
    [
        (_items, "/items/1", [], False),
        (_items, "/nowhere", ["GET /items/{item}"], False),
        (lambda: _with_mount("/sub", _items()), "/sub/items/1", ["GET /items/{item}"], False),
        (lambda: _with_mount("/sub", _items()), "/sub/nowhere", ["GET /items/{item}", "GET /sub/items/{item}"], True),
        (
            lambda: _with_mount("/sub", _items(_CopiesScope)),
            "/sub/items/1",
            ["GET /items/{item}", "GET /sub/items/{item}"],
            True,
        ),
        (lambda: _items(_CopiesScope), "/items/1", ["GET /items/{item}"], True),
        (lambda: _items(_AnswersFirst), "/items/1", ["GET /items/{item}"], True),
    ],
    ids=[
        "handler", "no-route", "handler-of-a-mounted-app", "no-route-in-a-mounted-app",
        "scope-copied-in-a-mounted-app", "scope-copied", "answered-before-routing",
    ],
)  # fmt: skip
def test_a_404_without_an_event_leaves_a_doubt_only_where_a_declared_route_may_have_given_it(
    make, path, listed, doubt, sampled
):
    app = make()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    if not sampled:
        handle.context.capture.journal.sampler = CountedOnly(SamplingSettings())
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get(path).status_code == 404
        handle.context.capture.journal.max_events = 0  # the next event evicts it
        handle.context.capture.journal.offer({"source": "log"})
        assert handle.context.capture.journal.records("http") == ()
        report = client.get(API).json()
    assert report["notExercised"] == listed
    assert any(LIMITED in text for text in report["limitations"]) is doubt


def test_a_stored_404_of_a_declared_route_whose_scope_was_copied_refuses_the_list():
    app = _items(_CopiesScope)
    install(app, enabled="ON", show_banner=False, config_scan=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/items/1").status_code == 404
        assert client.get(API).json()["notExercised"] == []


@pytest.mark.parametrize("surface", ["console", "tool", "command-line"])
def test_every_output_that_shows_the_list_states_the_requests_it_cannot_place(surface):
    app = FastAPI()
    app.add_api_route("/uncalled", lambda: {})
    app.mount("/opaque", _opaque_asgi)
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON", cli_enabled="ON")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get("/opaque/x").status_code == 200
        handle.context.capture.journal.max_events = 0
        handle.context.capture.journal.offer({"source": "log"})
        if surface == "console":
            shown = client.get(API).text
        elif surface == "tool":
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_runtime_insights"}}
            shown = client.post("/sharpit/api/mcp", json=call).text
        else:
            shown = render(client.post("/sharpit/api/cli/tools/get_runtime_insights", json={}).json(), color=False)
    assert "GET /uncalled" in shown
    assert (
        "1 request without a matched route has no recorded event left to compare with the declared routes, so a route "
        "listed as not exercised may have been reached by it."
    ) in shown
