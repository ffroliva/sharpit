"""SEC-AI-001 over the route table: public AI chat and MCP endpoints (nothing is called)."""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.security import HTTPBearer
from fastapi.testclient import TestClient
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from fastapi import APIRouter, Depends, FastAPI, Security, WebSocket
from sharpit import install
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.security import Inputs, Unknown, View
from sharpit.engine.collectors.security.report import RULE_DEFINITIONS, RULES, SecurityService
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.fastapi.introspector import FastApiIntrospector

if TYPE_CHECKING:
    from tests.engine.collectors.security.conftest import RuleEval

RuleRun = Callable[..., list[tuple[str, str]]]
RULE = "SEC-AI-001"
PLANTED_SECRET = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"


class Wrapper:
    """A hand-written pure-ASGI wrapper: a mount the introspector cannot read."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class _Backend(AuthenticationBackend):
    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, SimpleUser] | None:
        return None


def _never(*_args: Any) -> str:
    raise AssertionError("a dependency or endpoint was called")


def _custom_guard() -> str:
    return _never()


def _app(*routes: str, **kwargs: Any) -> FastAPI:
    """An app whose ``METHOD /path`` routes carry the dependencies in ``kwargs`` (none: public)."""
    app = FastAPI()
    for route in routes:
        method, _, path = route.partition(" ")
        app.add_api_route(path, _never, methods=[method], **kwargs)
    return app


def test_definition_is_bootui_sec_ai_001():
    # derived: AgenticSecurityRules.NAME_PUBLIC_ENDPOINT, SEVERITY_PUBLIC_ENDPOINT and LEARN_MORE
    found = {d.id: d for d in RULE_DEFINITIONS}.get(RULE)
    assert found is not None
    assert (found.name, found.category, found.severity, found.learn_more_url) == (
        "Publicly accessible AI or MCP endpoint",
        "AI & Agentic Security",
        "HIGH",
        "https://genai.owasp.org/",
    )


def test_public_ai_and_mcp_routes_are_flagged(run_rule: RuleRun):
    # ported: AgenticSecurityRulesTests.recordsFindingsAcrossAllFourAgenticRulesAndConcludesWhenComplete
    app = _app("POST /mcp", "POST /api/chat", "GET /items")
    assert run_rule(RULE, app) == [
        ("POST /mcp", "POST /mcp (MCP) permits unauthenticated access."),
        ("POST /api/chat", "POST /api/chat (AI chat) permits unauthenticated access."),
    ]


def test_finding_carries_the_rule_severity(check_rule: RuleEval):
    # derived: AgenticSecurityRules.SEVERITY_PUBLIC_ENDPOINT
    found = [f for f in check_rule(RULE, _app("POST /mcp")).evaluation.findings if f.rule_id == RULE]
    assert [f.severity for f in found] == ["HIGH"]


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/mcp", "MCP"),
        ("/MCP", "MCP"),
        ("/mcp/tools", "MCP"),
        ("/v1/mcp", "MCP"),
        ("/ai", "AI chat"),
        ("/ai/complete", "AI chat"),
        ("/api/ai", "AI chat"),
        ("/api/ai/complete", "AI chat"),
        ("/chat", "AI chat"),
        ("/Chat/rooms", "AI chat"),
        ("/api/chat", "AI chat"),
        ("/api/chat/rooms", "AI chat"),
        ("/assistant", "AI chat"),
        ("/assistant/ask", "AI chat"),
        ("/chatbot", None),
        ("/mcpx", None),
        ("/aiq", None),
        ("/api/assistant", None),
        ("/items/chat", None),
    ],
)
def test_route_classification(run_rule: RuleRun, path: str, kind: str | None):
    # derived: SpringAgenticSecurityCollector.classifyAiRoute
    found = run_rule(RULE, _app(f"POST {path}"))
    assert [m for _, m in found] == ([] if kind is None else [f"POST {path} ({kind}) permits unauthenticated access."])


def test_a_required_security_scheme_is_not_a_finding(check_rule: RuleEval):
    # derived: AgenticSecurityRules.append (a route requiring authentication is not reported)
    result = check_rule(RULE, _app("POST /mcp", "POST /api/chat", dependencies=[Depends(HTTPBearer())]))
    assert (result.evaluated, result.skipped, result.targets) == (True, False, [])


def test_the_rule_does_not_apply_without_an_ai_route(check_rule: RuleEval):
    # ported: AgenticSecurityRulesTests.notApplicableLeavesReportCountsAndCoverageCompletelyUntouched
    result = check_rule(RULE, _app("POST /items", "GET /health"))
    assert (result.evaluated, result.skipped, result.targets) == (False, False, [])


def test_not_applicable_leaves_the_other_rules_and_the_limitations_untouched(check_rule: RuleEval):
    # ported: AgenticSecurityRulesTests.notApplicableLeavesReportCountsAndCoverageCompletelyUntouched
    plain = check_rule(RULE, _app("POST /items")).evaluation
    withai = check_rule(RULE, _app("POST /items", "POST /mcp", dependencies=[Depends(HTTPBearer())])).evaluation
    assert tuple(i for i in withai.evaluated if i != RULE) == plain.evaluated
    assert withai.skipped == plain.skipped


def test_a_custom_dependency_is_unknown_not_public(check_rule: RuleEval):
    # derived: AgenticSecurityRules.append (unreadable authentication stays unknown, never a finding or a pass)
    result = check_rule(RULE, _app("POST /mcp", dependencies=[Depends(_custom_guard)]))
    assert (result.evaluated, result.skipped, result.targets) == (False, True, [])
    assert result.reason is not None


def test_an_optional_scheme_is_unknown_not_public(check_rule: RuleEval):
    # derived: AgenticSecurityRules.append (a scheme that does not enforce is not proof of a public route)
    result = check_rule(RULE, _app("POST /mcp", dependencies=[Depends(HTTPBearer(auto_error=False))]))
    assert (result.evaluated, result.skipped, result.targets) == (False, True, [])


def test_an_authentication_middleware_makes_the_route_unknown(check_rule: RuleEval):
    # derived: AgenticSecurityRules.append (a global authentication layer that is not read stays unknown)
    app = _app("POST /mcp")
    app.add_middleware(AuthenticationMiddleware, backend=_Backend())
    result = check_rule(RULE, app)
    assert (result.evaluated, result.skipped, result.targets) == (False, True, [])


def test_an_authenticated_mount_does_not_hide_a_public_route_outside_it(check_rule: RuleEval):
    app = _app("POST /ai/chat")
    app.mount("/admin", AuthenticationMiddleware(Wrapper(FastAPI()), backend=_Backend()))
    result = check_rule(RULE, app)
    assert (result.evaluated, result.skipped, result.targets) == (True, False, ["POST /ai/chat"])


def test_a_mounted_mcp_app_is_unknown_not_public(check_rule: RuleEval):
    # derived: AgenticSecurityRules.append (the usual Python MCP shape is a mounted ASGI app whose guard is not read)
    app = _app("GET /items")
    app.router.routes.append(Mount("/mcp", app=Wrapper(FastAPI())))
    result = check_rule(RULE, app)
    assert (result.evaluated, result.skipped, result.targets) == (False, True, [])


def test_a_finding_survives_an_unknown_route(check_rule: RuleEval):
    # derived: SecurityScanner.report (a proven finding is reported even when other input is unreadable)
    app = _app("POST /api/chat")
    app.router.routes.append(Mount("/mcp", app=Wrapper(FastAPI())))
    result = check_rule(RULE, app)
    assert (result.evaluated, result.skipped, result.targets) == (True, False, ["POST /api/chat"])


def test_the_console_own_mcp_route_is_not_reported(check_rule: RuleEval, tmp_path: Path):
    # derived: SpringAgenticSecurityCollector.isBootUiRoute (the console's own routes are excluded)
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path), mcp_enabled="ON")
    result = check_rule(RULE, app)
    assert (result.evaluated, result.skipped, result.targets) == (False, False, [])


def test_a_planted_secret_in_a_route_never_reaches_the_report(tmp_path: Path):
    # derived: SecurityScannerTests (locations only; a literal in an application route is masked before any output)
    app = _app(f"POST /chat/{PLANTED_SECRET}")
    introspector = FastApiIntrospector(app)
    service = SecurityService(
        lambda: Inputs(introspector.security_model(), introspector.security_facts(), None, View()),
        DismissalStore(tmp_path / "state"),
        Masker(Exposure.MASKED, True),
        SingleFlight(),
        max_retained=10000,
    )
    output = json.dumps(service.scan())
    assert RULE in output
    assert PLANTED_SECRET not in output


async def _require_api_key(request: Request, call_next: RequestResponseEndpoint) -> Response:
    if "x-api-key" not in request.headers:
        return JSONResponse({}, status_code=401)
    return await call_next(request)


class Gate(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await _require_api_key(request, call_next)


def _cors_of_the_application() -> type:
    class CORSMiddleware(Wrapper):
        """An application class that only shares its name with Starlette's."""

    return CORSMiddleware


class _Keys:
    async def __call__(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await _require_api_key(request, call_next)


def _guarded(how: str) -> FastAPI:
    app = _app("POST /chat")
    if how == "decorator":
        app.middleware("http")(_require_api_key)
    elif how == "dispatch":
        app.add_middleware(BaseHTTPMiddleware, dispatch=_require_api_key)
    elif how == "partial":
        app.add_middleware(BaseHTTPMiddleware, dispatch=functools.partial(_require_api_key))
    elif how == "callable object":
        app.add_middleware(BaseHTTPMiddleware, dispatch=_Keys())
    elif how == "subclass":
        app.add_middleware(Gate)
    elif how == "asgi":
        app.add_middleware(Wrapper)
    else:
        app.add_middleware(_cors_of_the_application())
    return app


def _why(named: str) -> str:
    return (
        "Authentication of an AI or MCP route could not be fully determined. "
        f"sharpit cannot see what the middleware checks: {named}."
    )


def test_the_guard_of_the_reproduction_refuses_the_request():
    app = FastAPI()
    app.middleware("http")(_require_api_key)
    app.add_api_route("/chat", lambda: "ok", methods=["POST"])
    assert TestClient(app).post("/chat").status_code == 401


@pytest.mark.parametrize(
    ("how", "named"),
    [
        ("decorator", "_require_api_key"),
        ("dispatch", "_require_api_key"),
        ("partial", "_require_api_key"),
        ("callable object", "_Keys"),
        ("subclass", "Gate"),
        ("asgi", "Wrapper"),
        ("same name", "CORSMiddleware"),
    ],
)
def test_a_middleware_that_could_refuse_makes_the_route_unknown_and_is_named(
    check_rule: RuleEval, how: str, named: str
):
    # derived: AgenticSecurityRules.append (authentication that cannot be read stays unknown, never a finding)
    result = check_rule(RULE, _guarded(how))
    assert (result.targets, result.skipped, result.reason) == ([], True, _why(named))


@pytest.mark.parametrize(
    ("middleware", "options"),
    [
        (CORSMiddleware, {"allow_origins": ["https://app.example"]}),
        (GZipMiddleware, {}),
        (SessionMiddleware, {"secret_key": "s" * 40}),
        (TrustedHostMiddleware, {"allowed_hosts": ["app.example"]}),
        (HTTPSRedirectMiddleware, {}),
        (ProxyHeadersMiddleware, {}),
    ],
)
def test_a_middleware_that_never_authenticates_leaves_the_finding(
    run_rule: RuleRun, middleware: Any, options: dict[str, Any]
):
    app = _app("POST /chat")
    app.add_middleware(middleware, **options)
    assert [t for t, _ in run_rule(RULE, app)] == ["POST /chat"]


def test_the_console_own_middleware_leaves_the_finding(run_rule: RuleRun, tmp_path: Path):
    app = _app("POST /chat")
    app.add_middleware(CORSMiddleware)
    app.add_middleware(GZipMiddleware)
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path), mcp_enabled="ON")
    assert [t for t, _ in run_rule(RULE, app)] == ["POST /chat"]


@pytest.mark.parametrize("middleware", [Gate, AuthenticationMiddleware])
def test_a_guard_on_a_mounted_app_leaves_the_routes_outside_it_reported(run_rule: RuleRun, middleware: Any):
    sub = _app("POST /items")
    sub.add_middleware(middleware, **({"backend": _Backend()} if middleware is AuthenticationMiddleware else {}))
    app = _app("POST /chat")
    app.mount("/admin", sub)
    assert [t for t, _ in run_rule(RULE, app)] == ["POST /chat"]


def test_a_mounted_route_inherits_the_guard_of_the_application(check_rule: RuleEval):
    sub = _app("POST /chat")
    sub.add_middleware(GZipMiddleware)
    app = FastAPI()
    app.middleware("http")(_require_api_key)
    app.mount("/api", sub)
    result = check_rule(RULE, app)
    assert (result.targets, result.reason) == ([], _why("_require_api_key"))


def _yield_guard():
    yield _never()


def _public_key() -> str:
    return _never()


@pytest.mark.parametrize(
    "dependency", [Security(_public_key, scopes=["chat"]), Depends(_yield_guard)], ids=["security", "yield"]
)
def test_a_custom_security_or_yield_dependency_is_unknown(check_rule: RuleEval, dependency: Any):
    result = check_rule(RULE, _app("POST /chat", dependencies=[dependency]))
    assert (result.targets, result.skipped) == ([], True)


def test_a_router_dependency_is_unknown(check_rule: RuleEval):
    router = APIRouter(dependencies=[Depends(_custom_guard)])
    router.add_api_route("/chat", _never, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    result = check_rule(RULE, app)
    assert (result.targets, result.skipped) == ([], True)


def test_a_websocket_chat_route_is_unknown(check_rule: RuleEval):
    app = FastAPI()

    @app.websocket("/chat")
    async def chat(websocket: WebSocket) -> None:
        await websocket.accept()

    result = check_rule(RULE, app)
    assert (result.targets, result.skipped) == ([], True)


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat",
        "/api/v1/chat",
        "/v1/api/chat",
        "/api/v3/ai/complete",
        "/v2/assistant",
        "/v1/mcp/tools",
        "/V1/Chat/Completions",
        "/openai/v1/chat/completions",
        "/llm/chat/completions/",
        "/openai/deployments/{deployment}/chat/completions",
    ],
)
def test_versioned_and_openai_compatible_paths_are_classified(run_rule: RuleRun, path: str):
    # sharpit: an adaptation for Python APIs (parity row rule:SEC-AI-001:paths); BootUI matches the unversioned roots
    assert len(run_rule(RULE, _app(f"POST {path}"))) == 1


@pytest.mark.parametrize(
    "path",
    [
        "/chatham",
        "/v1/chatham",
        "/v1/chatbot",
        "/v\u0661/chat",  # a digit of another script is no version
        "/v1/items/chat",
        "/items/v1/chat",
        "/version1/chat",
        "/v1x/chat",
        "/groupchat/completions",
        "/llm/chat/completionsx",
        "/v1/completions",
    ],
)
def test_paths_that_only_look_alike_are_not_classified(run_rule: RuleRun, path: str):
    assert run_rule(RULE, _app(f"POST {path}")) == []


def test_one_middleware_in_front_of_two_routes_is_named_once(check_rule: RuleEval):
    app = _app("POST /chat", "POST /mcp")
    app.add_middleware(Gate)
    assert check_rule(RULE, app).reason == _why("Gate")


def test_a_route_whose_stack_was_not_read_is_unknown(inputs_of: Callable[..., Inputs]):
    inputs = inputs_of(_app("POST /chat"))
    unread = replace(inputs, model=replace(inputs.model, chains=()))
    rule = next(r for r in RULES if r.definition.id == RULE)
    assert isinstance(rule.check(unread), Unknown)


@pytest.mark.parametrize("beside_an_opaque_mount", [False, True])
def test_the_report_names_the_middleware(
    service_for: Callable[..., SecurityService], inputs_of: Callable[..., Inputs], beside_an_opaque_mount: bool
):
    app = _guarded("decorator")
    if beside_an_opaque_mount:
        app.router.routes.append(Mount("/legacy", app=Wrapper(FastAPI())))
    limitations = service_for(lambda: inputs_of(app)).scan()["evidence"]["limitations"]
    named = [item for item in limitations if item.endswith("middleware checks: _require_api_key.")]
    assert len(named) == 2  # SEC-AI-001 and SEC-AUTHZ-002


def test_a_parameter_guard_is_unknown(check_rule: RuleEval):
    async def chat(user: str = Depends(_custom_guard)) -> None:
        _never(user)

    app = FastAPI()
    app.add_api_route("/chat", chat, methods=["POST"])
    result = check_rule(RULE, app)
    assert (result.targets, result.skipped) == ([], True)


def test_a_planted_secret_in_a_dispatch_name_never_reaches_the_report(
    service_for: Callable[..., SecurityService], inputs_of: Callable[..., Inputs]
):
    async def dispatch(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    dispatch.__name__ = dispatch.__qualname__ = PLANTED_SECRET
    app = _app("POST /chat")
    app.middleware("http")(dispatch)
    output = json.dumps(service_for(lambda: inputs_of(app)).scan())
    assert "middleware checks:" in output
    assert PLANTED_SECRET not in output


def test_adding_first_and_removing_last_public_ai_route_are_verified_changes(
    service_for: Callable[..., SecurityService], inputs_of: Callable[..., Inputs], tmp_path: Path
) -> None:
    source = tmp_path / "app.py"
    source.write_text("", encoding="utf-8")
    current = [_app("GET /items")]
    service = service_for(lambda: inputs_of(current[0], source))

    first = service.scan()
    assert first["scan"]["status"] == "SCANNED"

    current[0] = _app("GET /items", "POST /chat")
    second = service.scan()
    assert second["scan"]["status"] == "SCANNED"
    added = second["violationDetails"]["changes"]
    assert added["complete"] is True
    assert added["newCount"] == 1
    assert added["unverifiedCount"] == 0

    current[0] = _app("GET /items")
    third = service.scan()
    assert third["scan"]["status"] == "SCANNED"
    removed = third["violationDetails"]["changes"]
    assert removed["complete"] is True
    assert removed["resolvedCount"] == 1
    assert removed["unverifiedCount"] == 0


def test_opaque_mount_without_ai_routes_keeps_sec_ai_001_unverified(
    service_for: Callable[..., SecurityService], inputs_of: Callable[..., Inputs], tmp_path: Path
) -> None:
    source = tmp_path / "app.py"
    source.write_text("", encoding="utf-8")
    first_app = _app("GET /items")
    first_app.router.routes.append(Mount("/legacy", app=Wrapper(FastAPI())))
    current = [first_app]
    service = service_for(lambda: inputs_of(current[0], source))

    service.scan()
    current[0] = _app("GET /items", "POST /chat")
    changes = service.scan()["violationDetails"]["changes"]
    ai_change = next(entry for entry in changes["rules"] if entry["ruleId"] == RULE)
    assert changes["complete"] is False
    assert ai_change == {"ruleId": RULE, "newCount": 0, "resolvedCount": 0, "unverifiedCount": 1}
