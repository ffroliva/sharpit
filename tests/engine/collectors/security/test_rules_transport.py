"""Session, CORS, OAuth2 endpoint and host/proxy rules (BootUI ``SecurityRules``; SEC-FAPI-001/003 are new)."""

from __future__ import annotations

import re
from collections import UserList
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.security import OAuth2AuthorizationCodeBearer, OpenIdConnect
from pydantic import AnyHttpUrl
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from fastapi import Depends, FastAPI
from sharpit.engine.collectors.pentesting import report as pentesting_report
from sharpit.engine.collectors.security import Inputs, View
from sharpit.engine.collectors.security.report import scan_evaluation
from sharpit.engine.spi import SecuredRoute, SecurityFacts, SecurityModel

if TYPE_CHECKING:
    from tests.engine.collectors.security.conftest import RuleEval

RuleRun = Callable[..., list[tuple[str, str]]]
LONG_SECRET = "x" * 40
SHORT_SECRET = "s3cr3t-signing-key"  # 18 characters


class SessionMiddleware:
    """Stands in for Starlette's (which needs ``itsdangerous``): same name and options."""

    __module__ = "starlette.middleware.sessions"  # the dotted name tells Starlette's from an application's

    def __init__(self, app: ASGIApp, secret_key: str, same_site: str = "lax", https_only: bool = False) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


def _app(*middleware: tuple[Any, dict[str, Any]]) -> FastAPI:
    app = FastAPI()
    for cls, options in middleware:
        app.add_middleware(cls, **options)
    app.get("/items")(lambda: "items")
    return app


def _targets(found: list[tuple[str, str]]) -> list[str]:
    return [target for target, _ in found]


def test_session_cookie_without_https_only(run_rule: RuleRun):
    # ported: SecurityRulesTests.sessionCookieSecureReviewsProductionWithoutDirectTls
    plain = _app((SessionMiddleware, {"secret_key": LONG_SECRET}))
    explicitly_insecure = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": False}))
    secure = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": True}))
    assert _targets(run_rule("SEC-SESSION-002", plain)) == []
    assert _targets(run_rule("SEC-SESSION-002", explicitly_insecure)) == ["SessionMiddleware"]
    found = [_targets(run_rule("SEC-SESSION-002", app, view=View(production=True))) for app in (plain, secure)]
    assert found == [["SessionMiddleware"], []]


def test_session_cookie_same_site_none(run_rule: RuleRun):
    none = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none"}))
    lax = _app((SessionMiddleware, {"secret_key": LONG_SECRET}))
    found = [_targets(run_rule("SEC-SESSION-004", app)) for app in (none, lax)]
    assert found == [["SessionMiddleware"], []]


def test_session_cookie_same_site_none_escalates_when_secure_is_explicitly_disabled(check_rule: RuleEval):
    # ported: SecurityRulesTests.sameSiteNoneIsLowByDefaultAndMediumWhenPairedWithSecureFalse
    none = check_rule(
        "SEC-SESSION-004",
        _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none", "https_only": True})),
    )
    insecure = check_rule(
        "SEC-SESSION-004",
        _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none", "https_only": False})),
    )

    assert [finding.severity for finding in none.evaluation.findings if finding.rule_id == "SEC-SESSION-004"] == ["LOW"]
    assert [finding.severity for finding in insecure.evaluation.findings if finding.rule_id == "SEC-SESSION-004"] == [
        "MEDIUM"
    ]


@pytest.mark.parametrize(
    ("options", "severity", "rejected"),
    [({}, "MEDIUM", True), ({"https_only": True}, "LOW", False), ({"https_only": object()}, "LOW", False)],
    ids=["omitted", "secure", "unreadable"],
)
def test_same_site_none_counts_an_omitted_https_only_as_off(
    check_rule: RuleEval, options: dict[str, Any], severity: str, rejected: bool
):
    app = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none", **options}))

    findings = check_rule("SEC-SESSION-004", app).evaluation.findings

    [found] = [finding for finding in findings if finding.rule_id == "SEC-SESSION-004"]
    assert found.severity == severity
    assert ("browsers reject" in found.message) is rejected


def test_low_same_site_finding_uses_bootui_low_wording(service_for, inputs_of):
    # derived: BootUI 2.7.0 SessionCookieSameSiteRule
    app = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none", "https_only": True}))
    report = service_for(lambda: inputs_of(app)).scan()
    result = next(row for row in report["results"] if row["id"] == "SEC-SESSION-004")

    assert result["severity"] == "LOW"
    assert result["description"] == (
        'Reviews explicit same_site="none", which lets browsers attach the session cookie to cross-site requests, '
        "escalating to MEDIUM when https_only is off (False or omitted). An unset or omitted same_site, Lax and "
        "Strict are not findings."
    )
    assert result["recommendation"] == (
        "Keep None only for intentional cross-site delivery (for example embedded or SAML POST flows) with Secure "
        "and CSRF protection; otherwise use Lax or Strict."
    )
    assert result["sampleViolations"] == [
        'same_site="none" sends the session cookie on cross-site requests; confirm cross-site delivery is intended.'
    ]


def test_retired_session_cookie_checks_remain_covered_by_security_rules(run_rule: RuleRun):
    # derived: retired PT-A02-004 maps to SEC-SESSION-002 and PT-A02-006 maps to SEC-SESSION-004
    assert {"PT-A02-004", "PT-A02-006"}.isdisjoint(pentesting_report.RULE_ORDER)

    insecure = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": False, "same_site": "none"}))
    assert _targets(run_rule("SEC-SESSION-002", insecure, view=View(production=True))) == ["SessionMiddleware"]
    assert _targets(run_rule("SEC-SESSION-004", insecure)) == ["SessionMiddleware"]


def test_session_severity_overrides_reach_report(service_for, inputs_of):
    insecure = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": False, "same_site": "none"}))
    report = service_for(lambda: inputs_of(insecure)).scan()
    results = {result["id"]: result for result in report["results"]}

    assert results["SEC-SESSION-002"]["severity"] == "LOW"
    assert results["SEC-SESSION-004"]["severity"] == "MEDIUM"


def test_dismissing_medium_session_occurrence_lowers_remaining_rule_severity(service_for, inputs_of):
    sub = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": False, "same_site": "none"}))
    app = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "same_site": "none", "https_only": True}))
    app.router.routes.append(Mount("/api", app=sub))
    service = service_for(lambda: inputs_of(app))

    scanned = service.scan()
    result = next(row for row in scanned["results"] if row["id"] == "SEC-SESSION-004")
    assert result["severity"] == "MEDIUM"
    assert result["violationCount"] == 2

    service.dismissals.dismiss_finding("SEC-SESSION-004", "SessionMiddleware at /api")
    report = service.report()
    remaining = next(row for row in report["results"] if row["id"] == "SEC-SESSION-004")

    assert remaining["severity"] == "LOW"
    assert remaining["violationCount"] == 1
    before, after = ({c["severity"]: c["count"] for c in r["severityCounts"]} for r in (scanned, report))
    assert after == before | {"MEDIUM": before["MEDIUM"] - 1}  # the dismissed occurrence, and nothing else


def test_session_secret_shorter_than_32_characters(run_rule: RuleRun):
    short = _app((SessionMiddleware, {"secret_key": SHORT_SECRET}))
    long = _app((SessionMiddleware, {"secret_key": LONG_SECRET}))
    found = [_targets(run_rule("SEC-SESSION-008", app)) for app in (short, long)]
    assert found == [["SessionMiddleware"], []]


def test_session_secret_message_has_no_secret(run_rule: RuleRun):
    found = run_rule("SEC-SESSION-008", _app((SessionMiddleware, {"secret_key": SHORT_SECRET})))
    assert found != []
    assert SHORT_SECRET not in repr(found)


def test_cors_wildcard_without_credentials(run_rule: RuleRun):
    # derived: SecurityRulesTests.corsWildcardOriginWithoutCredentials
    wildcard = _app((CORSMiddleware, {"allow_origins": ["*"]}))
    credentialed = _app((CORSMiddleware, {"allow_origins": ["*"], "allow_credentials": True}))
    listed = _app((CORSMiddleware, {"allow_origins": ["https://app.example"]}))
    found = [_targets(run_rule("SEC-CORS-001", app)) for app in (wildcard, credentialed, listed)]
    assert found == [["CORSMiddleware"], [], []]


def test_cors_wildcard_with_credentials(run_rule: RuleRun):
    # derived: SecurityRulesTests.corsWildcardWithCredentials
    credentialed = _app((CORSMiddleware, {"allow_origins": ["*"], "allow_credentials": True}))
    wildcard = _app((CORSMiddleware, {"allow_origins": ["*"]}))
    found = [_targets(run_rule("SEC-CORS-002", app)) for app in (credentialed, wildcard)]
    assert found == [["CORSMiddleware"], []]


def test_cors_broad_origin_regex(run_rule: RuleRun):
    broad = _app((CORSMiddleware, {"allow_origin_regex": "https?://.*"}))
    anchored = _app((CORSMiddleware, {"allow_origin_regex": r"https://[a-z0-9-]+\.example\.com"}))
    found = [_targets(run_rule("SEC-CORS-006", app)) for app in (broad, anchored)]
    assert found == [["CORSMiddleware"], []]


def _schemed(scheme: Any) -> FastAPI:
    app = FastAPI()

    @app.get("/me")
    def me(token: str = Depends(scheme)) -> str:  # pyright: ignore[reportUnusedFunction]
        raise AssertionError("an endpoint was called")

    return app


def test_openid_connect_url_over_http(run_rule: RuleRun):
    remote = _schemed(OpenIdConnect(openIdConnectUrl="http://idp.example/.well-known/openid-configuration"))
    loopback = _schemed(OpenIdConnect(openIdConnectUrl="http://localhost:8080/.well-known/openid-configuration"))
    secure = _schemed(OpenIdConnect(openIdConnectUrl="https://idp.example/.well-known/openid-configuration"))
    assert _targets(run_rule("SEC-OAUTH-004", remote)) == []
    found = [_targets(run_rule("SEC-OAUTH-004", app, view=View(production=True))) for app in (remote, loopback, secure)]
    assert found == [["OpenIdConnect openIdConnectUrl"], [], []]


def test_oauth2_flow_url_over_http(run_rule: RuleRun):
    scheme = OAuth2AuthorizationCodeBearer(
        authorizationUrl="http://idp.example/authorize", tokenUrl="token", refreshUrl="https://idp.example/refresh"
    )
    app = _schemed(scheme)
    assert _targets(run_rule("SEC-OAUTH-006", app)) == []
    found = _targets(run_rule("SEC-OAUTH-006", app, view=View(production=True)))
    assert found == ["OAuth2AuthorizationCodeBearer authorizationUrl"]


def test_host_header_not_restricted(run_rule: RuleRun):
    missing = _app()
    any_host = _app((TrustedHostMiddleware, {"allowed_hosts": ["*"]}))
    listed = _app((TrustedHostMiddleware, {"allowed_hosts": ["app.example"]}))
    found = [_targets(run_rule("SEC-FAPI-001", app)) for app in (missing, any_host, listed)]
    assert found == [["ASGI middleware stack"], ["TrustedHostMiddleware"], []]


def test_proxy_headers_trusted_from_any_host(run_rule: RuleRun):
    any_proxy = _app((ProxyHeadersMiddleware, {"trusted_hosts": "*"}))
    listed = _app((ProxyHeadersMiddleware, {"trusted_hosts": ["10.0.0.1"]}))
    found = [_targets(run_rule("SEC-FAPI-003", app)) for app in (any_proxy, listed)]
    assert found == [["ProxyHeadersMiddleware"], []]


def test_proxy_rule_keeps_its_own_trigger_where_the_pentesting_forwarded_header_check_fires(run_rule: RuleRun):
    # PT-A05-044 fires for the middleware's presence; this rule fires only for trusted_hosts="*"
    listed = _app((ProxyHeadersMiddleware, {"trusted_hosts": ["10.0.0.1"]}))
    present = _app((ProxyHeadersMiddleware, {}))
    assert run_rule("SEC-FAPI-003", listed) == []
    assert run_rule("SEC-FAPI-003", present) == []


class _TupleOrigins(tuple[str, ...]):
    pass


class _SettingsOrigins(UserList[str]):
    pass


@pytest.mark.parametrize(
    ("args", "kwargs", "expected_skipped", "expected_evaluated", "expected_findings"),
    [
        ((["*"],), {}, (), ("SEC-CORS-001", "SEC-CORS-002", "SEC-CORS-006"), ("SEC-CORS-001",)),
        ((), {"allow_origins": _SettingsOrigins(["*"])}, ("SEC-CORS-001", "SEC-CORS-002"), ("SEC-CORS-006",), ()),
        ((), {"allow_origins": _TupleOrigins(["*"])}, ("SEC-CORS-001", "SEC-CORS-002"), ("SEC-CORS-006",), ()),
        (
            (),
            {"allow_origins": ["*"], "allow_credentials": 1},
            ("SEC-CORS-001", "SEC-CORS-002"),
            ("SEC-CORS-006",),
            (),
        ),
        ((), {"allow_origin_regex": "[unclosed"}, ("SEC-CORS-006",), ("SEC-CORS-001", "SEC-CORS-002"), ()),
    ],
    ids=["positional", "settings-list", "tuple-subclass", "truthy-non-bool", "invalid-regex"],
)
def test_cors_rules_skip_on_positional_and_untyped_options(
    inputs_of: Callable[..., Inputs],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    expected_skipped: tuple[str, ...],
    expected_evaluated: tuple[str, ...],
    expected_findings: tuple[str, ...],
):
    # adapted from: SecurityRulesTests.corsWildcardOriginRuleIsSkippedWhenOnlyACustomCorsSourceIsPresent
    app = FastAPI()
    app.add_middleware(CORSMiddleware, *args, **kwargs)
    app.get("/items")(lambda: "items")
    evaluation = scan_evaluation(inputs_of(app))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    for rule_id in expected_skipped:
        assert rule_id in evaluation.skipped
        assert rule_id not in evaluation.evaluated
        assert skip_reasons.get(rule_id)
    for rule_id in expected_evaluated:
        assert rule_id in evaluation.evaluated
        assert rule_id not in evaluation.skipped
    assert tuple(f.rule_id for f in evaluation.findings if f.rule_id.startswith("SEC-CORS-")) == expected_findings
    cors_lims = [item for item in evaluation.evidence["limitations"] if "CORSMiddleware" in item]
    assert len(cors_lims) == (0 if args else 1)
    assert not any(item.startswith("SEC-CORS-") for item in evaluation.evidence["limitations"])


@pytest.mark.parametrize(
    ("args", "kwargs", "expected_skipped", "expected_evaluated", "expected_findings"),
    [
        (
            (SHORT_SECRET,),
            {},
            (),
            ("SEC-SESSION-002", "SEC-SESSION-004", "SEC-SESSION-008"),
            ("SEC-SESSION-002", "SEC-SESSION-008"),
        ),
        (
            (),
            {"secret_key": LONG_SECRET, "https_only": 1},
            ("SEC-SESSION-002",),
            ("SEC-SESSION-004", "SEC-SESSION-008"),
            (),
        ),
        (
            (),
            {"secret_key": object(), "same_site": 123},
            ("SEC-SESSION-004", "SEC-SESSION-008"),
            ("SEC-SESSION-002",),
            ("SEC-SESSION-002",),
        ),
    ],
    ids=["positional", "truthy-non-bool", "untyped-options"],
)
def test_session_rules_skip_on_positional_and_untyped_options(
    inputs_of: Callable[..., Inputs],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    expected_skipped: tuple[str, ...],
    expected_evaluated: tuple[str, ...],
    expected_findings: tuple[str, ...],
):
    # adapted from: SecurityRulesTests.corsWildcardOriginRuleIsSkippedWhenOnlyACustomCorsSourceIsPresent
    app = FastAPI()
    app.add_middleware(SessionMiddleware, *args, **kwargs)
    app.get("/items")(lambda: "items")
    evaluation = scan_evaluation(inputs_of(app, view=View(production=True)))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    for rule_id in expected_skipped:
        assert rule_id in evaluation.skipped
        assert rule_id not in evaluation.evaluated
        assert skip_reasons.get(rule_id)
    for rule_id in expected_evaluated:
        assert rule_id in evaluation.evaluated
        assert rule_id not in evaluation.skipped
    assert tuple(f.rule_id for f in evaluation.findings if f.rule_id.startswith("SEC-SESSION-")) == expected_findings
    session_lims = [item for item in evaluation.evidence["limitations"] if "SessionMiddleware" in item]
    assert len(session_lims) == (0 if args else 1)
    assert not any(item.startswith("SEC-SESSION-") for item in evaluation.evidence["limitations"])


def test_cors_wildcard_with_non_bool_credentials_skips_both_credentials_rules(check_rule: RuleEval):
    app = _app((CORSMiddleware, {"allow_origins": ["*"], "allow_credentials": 1}))
    outcome = check_rule("SEC-CORS-001", app)
    assert outcome.evaluated is False
    assert outcome.skipped is True
    assert outcome.targets == []
    assert outcome.reason
    assert "SEC-CORS-002" in outcome.evaluation.skipped
    assert getattr(outcome.evaluation.detail, "skip_reasons", {}).get("SEC-CORS-002")
    assert "SEC-CORS-002" in outcome.evaluation.skipped
    assert "SEC-CORS-006" in outcome.evaluation.evaluated


def test_findings_first_cors_reports_readable_wildcard_with_unreadable_middleware(check_rule: RuleEval):
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=[object()])
    app.add_middleware(CORSMiddleware, allow_origins=["*"])
    outcome = check_rule("SEC-CORS-001", app)
    assert outcome.targets == ["CORSMiddleware"]


def test_cors_wildcard_with_compiled_regex_reports_sec_cors_001(check_rule: RuleEval):
    app = _app((CORSMiddleware, {"allow_origins": ["*"], "allow_origin_regex": re.compile(r"https://app\.example")}))
    outcome = check_rule("SEC-CORS-001", app)
    assert outcome.evaluated is True
    assert outcome.skipped is False
    assert outcome.targets == ["CORSMiddleware"]
    assert "SEC-CORS-002" in outcome.evaluation.evaluated
    assert "SEC-CORS-006" in outcome.evaluation.skipped


@pytest.mark.parametrize(
    ("args", "kwargs", "same_site_skipped", "secret_skipped"),
    [
        ((SHORT_SECRET,), {"https_only": False}, False, False),
        ((), {"secret_key": object(), "https_only": False}, False, True),
    ],
    ids=["positional-secret", "custom-secret-object"],
)
def test_session_https_only_false_reports_sec_session_002_with_positional_or_custom_secret(
    check_rule: RuleEval,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    same_site_skipped: bool,
    secret_skipped: bool,
):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, *args, **kwargs)
    app.get("/items")(lambda: "items")
    outcome = check_rule("SEC-SESSION-002", app, view=View(production=True))
    assert outcome.evaluated is True
    assert outcome.skipped is False
    assert outcome.targets == ["SessionMiddleware"]
    assert ("SEC-SESSION-008" in outcome.evaluation.skipped) is secret_skipped
    assert ("SEC-SESSION-008" in [item.rule_id for item in outcome.evaluation.findings]) is not secret_skipped
    assert ("SEC-SESSION-004" in outcome.evaluation.skipped) is same_site_skipped


@pytest.mark.parametrize(
    "origins",
    [
        [AnyHttpUrl("https://app.example")],
        [object()],
    ],
    ids=["pydantic-url", "custom-object"],
)
def test_cors_origins_with_non_str_item_stays_unknown(check_rule: RuleEval, origins: list[Any]):
    app = _app((CORSMiddleware, {"allow_origins": origins}))
    outcome = check_rule("SEC-CORS-001", app)
    assert outcome.skipped is True
    assert outcome.evaluated is False
    assert outcome.targets == []
    assert "SEC-CORS-002" in outcome.evaluation.skipped
    assert "SEC-CORS-006" in outcome.evaluation.evaluated
    cors_lims = [item for item in outcome.evaluation.evidence["limitations"] if "CORSMiddleware" in item]
    assert len(cors_lims) == 1


def test_sec_fapi_001_unread_middleware_stack_is_skipped_with_reason():
    model = SecurityModel(
        True,
        (),
        (),
        (SecuredRoute(("GET",), "/items", "app:items"),),
        ("Middleware stack could not be read.",),
    )
    evaluation = scan_evaluation(Inputs(model, SecurityFacts(False, None, (), (), ()), None))
    skip_reasons = getattr(evaluation.detail, "skip_reasons", {})
    assert "SEC-FAPI-001" in evaluation.skipped
    assert "SEC-FAPI-001" not in evaluation.evaluated
    assert not any(f.rule_id == "SEC-FAPI-001" for f in evaluation.findings)
    assert skip_reasons.get("SEC-FAPI-001") == "Middleware stack could not be read."
    assert [item for item in evaluation.evidence["limitations"] if "Middleware stack" in item] == [
        "Middleware stack could not be read."
    ]


def test_explicit_insecure_cookie_outside_production_has_its_own_low_wording(service_for, inputs_of):
    # derived: BootUI 2.7.0 SessionCookieSecureRule
    app = _app((SessionMiddleware, {"secret_key": LONG_SECRET, "https_only": False}))
    report = service_for(lambda: inputs_of(app)).scan()
    result = next(row for row in report["results"] if row["id"] == "SEC-SESSION-002")

    assert result["severity"] == "LOW"
    wording = "SessionMiddleware sets https_only=False explicitly; set it to True before deploying over HTTPS."
    assert [wording in sample for sample in result["sampleViolations"]] == [True]
