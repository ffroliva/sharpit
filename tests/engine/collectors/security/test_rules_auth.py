"""Authentication, authorization and CSRF rules over route schemes and middleware stacks (nothing is called)."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi.security import APIKeyCookie, HTTPBasic, HTTPBearer, OAuth2PasswordBearer
from starlette.authentication import AuthenticationBackend
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Host, Mount
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from fastapi import Depends, FastAPI, Security
from sharpit.engine.collectors.security import Inputs, View
from sharpit.engine.collectors.security.report import scan_evaluation
from sharpit.engine.spi import SecuredRoute, SecurityFacts, SecurityModel, SecurityScheme

RuleRun = Callable[..., list[tuple[str, str]]]
if TYPE_CHECKING:
    from tests.engine.collectors.security.conftest import RuleEval


class Wrapper:
    """A hand-written pure-ASGI wrapper (not a Starlette middleware class)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class CSRFMiddleware(Wrapper):
    """Stands in for ``starlette_csrf.CSRFMiddleware``."""


def _never(*_args: Any) -> str:
    raise AssertionError("a dependency or endpoint was called")


def _targets(found: list[tuple[str, str]]) -> list[str]:
    return [target for target, _ in found]


def _with(scheme: Any, *, method: str = "get", path: str = "/items", https: bool = False) -> FastAPI:
    app = FastAPI()
    if https:
        app.add_middleware(HTTPSRedirectMiddleware)
    app.add_api_route(path, _never, methods=[method.upper()], dependencies=[Depends(scheme)])
    return app


def test_http_basic_without_https(run_rule: RuleRun):
    # ported: SecurityRulesTests.basicAuthWithoutTlsFiresInProduction
    # ported: SecurityRulesTests.basicAuthWithoutTlsIsIgnoredOutsideProduction
    app = _with(HTTPBasic())
    assert _targets(run_rule("SEC-AUTH-007", app)) == []
    assert _targets(run_rule("SEC-AUTH-007", app, view=View(production=True))) == ["GET /items"]
    assert _targets(run_rule("SEC-AUTH-007", _with(HTTPBasic(), https=True), view=View(production=True))) == []


def test_password_form_login_without_https(run_rule: RuleRun):
    # ported: SecurityRulesTests.formLoginWithoutTlsFiresInProduction
    # ported: SecurityRulesTests.formLoginWithoutTlsIsIgnoredOutsideProduction
    bearer = OAuth2PasswordBearer(tokenUrl="token")
    app = _with(bearer)
    assert _targets(run_rule("SEC-AUTH-010", app)) == []
    assert _targets(run_rule("SEC-AUTH-010", app, view=View(production=True))) == ["GET /items"]
    assert _targets(run_rule("SEC-AUTH-010", _with(bearer, https=True), view=View(production=True))) == []


def _scoped_app() -> FastAPI:
    oauth2 = OAuth2PasswordBearer(tokenUrl="token", scopes={"admin": "admins"})

    def user(token: str = Depends(oauth2)) -> str:
        return _never(token)

    app = FastAPI()
    app.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(user)])
    app.add_api_route("/admin", _never, methods=["DELETE"], dependencies=[Security(user, scopes=["admin"])])
    app.add_api_route("/public", _never, methods=["POST"])
    app.add_api_route("/health", _never, methods=["GET"])
    return app


def test_unsecured_write_route_in_a_secured_app(run_rule: RuleRun):
    # derived: SecurityRulesTests.missingAuthorizationFilter (INFO in Python: public write routes can be intended)
    assert _targets(run_rule("SEC-AUTHZ-001", _scoped_app())) == ["POST /public"]


def test_scopes_floor_and_newest_classify_same(run_rule: RuleRun):
    # A ``Security(..., scopes=[...])`` route and a plain ``Depends`` route are both secured on the installed FastAPI;
    # CI runs this on the floor (0.115, ``security_scopes``) and the newest (``own_oauth_scopes``) alike.
    found = run_rule("SEC-AUTHZ-001", _scoped_app()) + run_rule("SEC-AUTHZ-002", _scoped_app())
    assert _targets(found) == ["POST /public"]


def test_blanket_permit_all(run_rule: RuleRun):
    # ported: SecurityScannerTests.blanketPermitAllRequiresEveryBoundedPathProbeToBeGranted
    # (static: no route secured)
    open_app = FastAPI()
    open_app.add_api_route("/items", _never, methods=["GET", "POST"])
    found = [_targets(run_rule("SEC-AUTHZ-002", app)) for app in (open_app, _scoped_app())]
    assert found == [["application"], []]


def test_wrapped_host_and_static_files_are_never_called_permit_all(run_rule: RuleRun):
    # R-fastapi-security council follow-ups: a Host route behind a hand-written wrapper is unknown (not unsecured),
    # and a hand-written wrapper around StaticFiles is served as is; neither crashes nor counts as secured
    sub = FastAPI()
    sub.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(OAuth2PasswordBearer(tokenUrl="t"))])
    app = FastAPI()
    app.router.routes.append(Host("api.example", app=Wrapper(sub)))
    app.router.routes.append(Mount("/static", app=Wrapper(StaticFiles(directory=tempfile.gettempdir()))))
    app.add_api_route("/items", _never, methods=["GET"])
    assert run_rule("SEC-AUTHZ-002", app) == []


def test_blanket_permit_all_stays_unknown_beside_an_authenticated_mount(check_rule: RuleEval):
    app = FastAPI()
    app.add_api_route("/items", _never, methods=["GET"])
    app.mount("/admin", AuthenticationMiddleware(Wrapper(FastAPI()), backend=AuthenticationBackend()))
    result = check_rule("SEC-AUTHZ-002", app)
    assert (result.evaluated, result.skipped, result.targets) == (False, True, [])


async def _pass_on(request: Request, call_next: RequestResponseEndpoint) -> Response:
    return await call_next(request)


def test_blanket_permit_all_is_unknown_behind_a_middleware_that_could_refuse(check_rule: RuleEval):
    app = FastAPI()
    app.add_api_route("/items", _never, methods=["GET"])
    app.middleware("http")(_pass_on)
    result = check_rule("SEC-AUTHZ-002", app)
    assert (result.targets, result.reason) == (
        [],
        "Complete structural authorization coverage is unavailable. "
        "sharpit cannot see what the middleware checks: _pass_on.",
    )


def test_blanket_permit_all_survives_middleware_that_never_authenticates(run_rule: RuleRun):
    app = FastAPI()
    app.add_api_route("/items", _never, methods=["GET"])
    app.add_middleware(CORSMiddleware)
    app.add_middleware(GZipMiddleware)
    assert _targets(run_rule("SEC-AUTHZ-002", app)) == ["application"]


def test_csrf_for_cookie_credentials(run_rule: RuleRun):
    # derived: SecurityRulesTests.csrfDisabledStateful
    cookie = APIKeyCookie(name="session")
    unprotected = _with(cookie, method="post")
    protected = _with(cookie, method="post")
    protected.add_middleware(CSRFMiddleware)
    read_only = _with(cookie, method="get")
    found = [_targets(run_rule("SEC-CSRF-001", app)) for app in (unprotected, protected, read_only)]
    assert found == [["POST /items"], [], []]


def test_csrf_for_http_basic(run_rule: RuleRun):
    # derived: SecurityRulesTests.csrfGloballyDisabled (HTTP Basic credentials are resent by browsers)
    found = [_targets(run_rule("SEC-CSRF-002", _with(HTTPBasic(), method=m))) for m in ("put", "get")]
    assert found == [["PUT /items"], []]


def test_public_openapi_for_a_secured_api(run_rule: RuleRun):
    secured = _with(OAuth2PasswordBearer(tokenUrl="token"))
    hidden = FastAPI(openapi_url=None)
    hidden.add_api_route("/items", _never, methods=["GET"], dependencies=[Depends(HTTPBasic())])
    open_app = FastAPI()
    open_app.add_api_route("/items", _never, methods=["GET"])
    found = [_targets(run_rule("SEC-FAPI-002", app)) for app in (secured, hidden, open_app)]
    assert found == [["/openapi.json"], [], []]


def test_optional_scheme_is_the_only_check(run_rule: RuleRun):
    optional = _with(OAuth2PasswordBearer(tokenUrl="token", auto_error=False))
    required = _with(OAuth2PasswordBearer(tokenUrl="token"))
    found = [_targets(run_rule("SEC-FAPI-004", app)) for app in (optional, required)]
    assert found == [["GET /items"], []]


def test_route_mixes_authentication_schemes(run_rule: RuleRun):
    app = FastAPI()
    both = [Depends(HTTPBasic()), Depends(OAuth2PasswordBearer(tokenUrl="token"))]
    app.add_api_route("/mixed", _never, methods=["GET"], dependencies=both)
    app.add_api_route("/single", _never, methods=["GET"], dependencies=[Depends(HTTPBasic())])
    assert _targets(run_rule("SEC-FAPI-005", app)) == ["GET /mixed"]


def test_public_openapi_rule_is_unchanged_where_the_pentesting_documentation_check_also_fires(run_rule: RuleRun):
    # PT-A05-041 is a pentesting finding with its own id; the advisor rule keeps its own trigger (secured routes)
    secured = _with(OAuth2PasswordBearer(tokenUrl="token"))
    with_proxy = _with(OAuth2PasswordBearer(tokenUrl="token"))
    with_proxy.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
    assert run_rule("SEC-FAPI-002", with_proxy) == run_rule("SEC-FAPI-002", secured)
    assert _targets(run_rule("SEC-FAPI-002", secured)) == ["/openapi.json"]


def test_sec_authz_002_with_opaque_route_is_skipped(inputs_of: Callable[..., Inputs]):
    # adapted from: SecurityScannerTests.missingRequiredOperationInventoryMakesScanStatusAndEvidencePartial
    sub = FastAPI()
    sub.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(OAuth2PasswordBearer(tokenUrl="t"))])
    app = FastAPI()
    app.router.routes.append(Host("api.example", app=Wrapper(sub)))
    app.add_api_route("/items", _never, methods=["GET"])
    evaluation = scan_evaluation(inputs_of(app))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    assert "SEC-AUTHZ-002" in evaluation.skipped
    assert "SEC-AUTHZ-002" not in evaluation.evaluated
    assert skip_reasons.get("SEC-AUTHZ-002") == "Complete structural authorization coverage is unavailable."
    assert "Mounted application at / has no inspectable routes." in evaluation.evidence["limitations"]
    assert not any(item.startswith("SEC-AUTHZ-") for item in evaluation.evidence["limitations"])
    assert not any(f.rule_id == "SEC-AUTHZ-002" for f in evaluation.findings)


def test_sec_authz_001_skips_route_behind_unreadable_custom_dependency(inputs_of: Callable[..., Inputs]):
    # adapted from: ReactiveSecurityScannerTests.unknownWebFiltersProduceExplicitSkippedRuleResults
    def custom_guard() -> None:
        _never()

    app = FastAPI()
    app.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(HTTPBasic())])
    app.add_api_route("/custom", _never, methods=["POST"], dependencies=[Depends(custom_guard)])
    evaluation = scan_evaluation(inputs_of(app))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    assert "SEC-AUTHZ-001" in evaluation.skipped
    assert "SEC-AUTHZ-001" not in evaluation.evaluated
    assert skip_reasons.get("SEC-AUTHZ-001")
    assert skip_reasons["SEC-AUTHZ-001"] in evaluation.evidence["limitations"]
    assert not any(item.startswith("SEC-AUTHZ-001 -") for item in evaluation.evidence["limitations"])
    assert not any(f.rule_id == "SEC-AUTHZ-001" for f in evaluation.findings)


def test_csrf_checks_skip_with_unread_middleware_stack():
    # adapted from: ReactiveSecurityScannerTests.unknownWebFiltersDoNotCreateMissingAuthorizationOrCsrfFindings
    routes = (
        SecuredRoute(
            ("POST",),
            "/cookie",
            "app:cookie",
            schemes=(SecurityScheme("fastapi.security.api_key.APIKeyCookie", True, ()),),
        ),
        SecuredRoute(
            ("POST",),
            "/basic",
            "app:basic",
            schemes=(SecurityScheme("fastapi.security.http.HTTPBasic", True, ()),),
        ),
    )
    model = SecurityModel(True, (), (), routes, ("Middleware stack could not be read.",))
    evaluation = scan_evaluation(Inputs(model, SecurityFacts(False, None, (), (), ()), None))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    assert not any(f.rule_id in {"SEC-CSRF-001", "SEC-CSRF-002"} for f in evaluation.findings)
    assert "SEC-CSRF-001" in evaluation.skipped
    assert "SEC-CSRF-002" in evaluation.skipped
    assert "SEC-CSRF-001" not in evaluation.evaluated
    assert "SEC-CSRF-002" not in evaluation.evaluated
    assert skip_reasons.get("SEC-CSRF-001")
    assert skip_reasons.get("SEC-CSRF-002")
    assert [item for item in evaluation.evidence["limitations"] if "Middleware stack" in item] == [
        "Middleware stack could not be read."
    ]


def test_sec_authz_001_custom_guard_on_get_gates_unguarded_write(check_rule: RuleEval):
    def custom_guard() -> None:
        _never()

    app = FastAPI()
    app.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(custom_guard)])
    app.add_api_route("/items", _never, methods=["POST"])
    outcome = check_rule("SEC-AUTHZ-001", app)
    assert outcome.evaluated is True
    assert outcome.skipped is False
    assert outcome.targets == ["POST /items"]


def test_findings_first_authz_reports_open_post_with_custom_guard_unknown(check_rule: RuleEval):
    def custom_guard() -> None:
        _never()

    app = FastAPI()
    app.add_api_route("/secure", _never, methods=["GET"], dependencies=[Depends(HTTPBearer())])
    app.add_api_route("/open", _never, methods=["POST"])
    app.add_api_route("/custom", _never, methods=["POST"], dependencies=[Depends(custom_guard)])
    outcome = check_rule("SEC-AUTHZ-001", app)
    assert outcome.targets == ["POST /open"]


def test_sec_authz_001_only_get_custom_guard_passes_not_skipped(check_rule: RuleEval):
    def custom_guard() -> None:
        _never()

    app = FastAPI()
    app.add_api_route("/me", _never, methods=["GET"], dependencies=[Depends(custom_guard)])
    outcome = check_rule("SEC-AUTHZ-001", app)
    assert outcome.evaluated is True
    assert outcome.skipped is False
    assert outcome.targets == []
