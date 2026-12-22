"""SEC-AI-001 over the route table: public AI chat and MCP endpoints (nothing is called)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.security import HTTPBearer
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send

from fastapi import Depends, FastAPI
from sharpit import install
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.security import Inputs, View
from sharpit.engine.collectors.security.report import RULE_DEFINITIONS, SecurityService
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
        ("/v1/mcp/tools", None),
        ("/aiq", None),
        ("/v1/chat", None),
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
