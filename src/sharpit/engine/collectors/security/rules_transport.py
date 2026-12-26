"""Session, CORS, OAuth2 endpoint and host/proxy rules over the middleware and scheme facts (never their values)."""

from __future__ import annotations

from collections.abc import Callable

from sharpit.engine.collectors.security import (
    Inputs,
    RuleOutcome,
    SecurityRule,
    Severity,
    Unknown,
    Violation,
    outcome,
    rule,
    simple,
)
from sharpit.engine.collectors.security.rules_common import _production_only
from sharpit.engine.spi import MiddlewareFacts

_SESSION_MANAGEMENT = "Session management"
_CORS = "https://fastapi.tiangolo.com/tutorial/cors/"
_SESSIONS = "https://www.starlette.io/middleware/#sessionmiddleware"
_OAUTH = "https://fastapi.tiangolo.com/advanced/security/oauth2-scopes/"
_MIDDLEWARE = "https://fastapi.tiangolo.com/advanced/middleware/"


def _of(inputs: Inputs, kind: str) -> list[MiddlewareFacts]:
    return [m for m in inputs.facts.middleware if simple(m.name) == kind]


def _at(m: MiddlewareFacts, kind: str, message: str, severity: Severity | None = None) -> Violation:
    """The violation for one middleware; a mounted app's names its mount in the target and the message."""
    if m.mount is None:
        return Violation(kind, message, severity=severity)
    return Violation(
        f"{kind} at {m.mount}",
        message.replace(kind, f"{kind} on the app mounted at {m.mount}", 1),
        severity=severity,
        scope=m.mount,
    )


def _middleware_noted(inputs: Inputs, kind: str) -> bool:
    return any(item.startswith(f"{kind} options") for item in inputs.facts.limitations)


def _flagged(
    kind: str,
    test: Callable[[MiddlewareFacts], bool],
    unknown: Callable[[MiddlewareFacts], bool],
    message: str,
    severity: Callable[[MiddlewareFacts], Severity | None] | None = None,
) -> Callable[[Inputs], RuleOutcome]:
    """One violation per ``kind`` middleware passing ``test``; unreadable options stay unknown when nothing matched."""

    def check(inputs: Inputs) -> RuleOutcome:
        entries = _of(inputs, kind)
        found = [_at(m, kind, message, severity(m) if severity else None) for m in entries if test(m)]
        return outcome(
            found,
            any(unknown(m) for m in entries),
            f"{kind} options could not be read.",
            noted=_middleware_noted(inputs, kind),
        )

    return check


_session_insecure_production = _production_only(
    _flagged(
        "SessionMiddleware",
        lambda m: "https_only" not in m.unreadable and "https_only" not in m.flags,
        lambda m: "https_only" in m.unreadable,
        "SessionMiddleware sends the session cookie without the Secure flag (https_only is off).",
    )
)
_session_insecure_explicit = _flagged(
    "SessionMiddleware",
    lambda m: "https_only_false" in m.flags,
    lambda m: "https_only" in m.unreadable,
    "SessionMiddleware sets https_only=False explicitly; set it to True before deploying over HTTPS.",
    lambda _m: "LOW",
)


def _session_insecure(inputs: Inputs) -> RuleOutcome:
    return _session_insecure_production(inputs) if inputs.view.production else _session_insecure_explicit(inputs)


def _session_same_site(inputs: Inputs) -> RuleOutcome:
    entries = _of(inputs, "SessionMiddleware")
    found: list[Violation] = []
    for middleware in entries:
        if "same_site_none" not in middleware.flags:
            continue
        # Starlette's default is https_only=False, so an omitted option is off.
        insecure = "https_only" not in middleware.flags and "https_only" not in middleware.unreadable
        message = (
            'same_site="none" is paired with https_only=False; browsers reject SameSite=None cookies without Secure.'
            if insecure
            else (
                'same_site="none" sends the session cookie on cross-site requests; confirm cross-site delivery '
                "is intended."
            )
        )
        found.append(_at(middleware, "SessionMiddleware", message, "MEDIUM" if insecure else "LOW"))
    return outcome(
        found,
        any("same_site" in middleware.unreadable for middleware in entries),
        "SessionMiddleware options could not be read.",
        noted=_middleware_noted(inputs, "SessionMiddleware"),
    )


_session_short_secret = _flagged(
    "SessionMiddleware",
    lambda m: "short_secret" in m.flags,
    lambda m: "secret_key" in m.unreadable,
    "SessionMiddleware signs sessions with a secret_key shorter than 32 characters.",
)
_cors_wildcard = _flagged(
    "CORSMiddleware",
    lambda m: "any_origin" in m.flags and "allow_credentials" not in m.unreadable and "credentials" not in m.flags,
    lambda m: "allow_origins" in m.unreadable or ("any_origin" in m.flags and "allow_credentials" in m.unreadable),
    'CORSMiddleware allows any origin ("*").',
)
_cors_credentials = _flagged(
    "CORSMiddleware",
    lambda m: "any_origin" in m.flags and "credentials" in m.flags,
    lambda m: "allow_origins" in m.unreadable or "allow_credentials" in m.unreadable,
    'CORSMiddleware allows any origin ("*") with allow_credentials=True; the request Origin is reflected.',
)


def _cors_broad(inputs: Inputs) -> RuleOutcome:
    entries = _of(inputs, "CORSMiddleware")
    found = [
        _at(
            m,
            "CORSMiddleware",
            "CORSMiddleware allow_origin_regex matches any host"
            f"{' with allow_credentials=True' if 'credentials' in m.flags else ''}.",
        )
        for m in entries
        if "broad_origin_regex" in m.flags
    ]
    return outcome(
        found,
        any("allow_origin_regex" in m.unreadable for m in entries),
        "CORSMiddleware options could not be read.",
        noted=_middleware_noted(inputs, "CORSMiddleware"),
    )


def _insecure_urls(fields: tuple[str, ...], kind: str | None) -> Callable[[Inputs], RuleOutcome]:
    def check(inputs: Inputs) -> list[Violation]:
        return [
            Violation(
                f"{simple(u.scheme)} {u.field}", f"{simple(u.scheme)} declares an http:// {u.field} to a remote host."
            )
            for u in inputs.facts.scheme_urls
            if u.insecure and u.field in fields and (kind is None or simple(u.scheme) == kind)
        ]

    return _production_only(check)


def _host_header(inputs: Inputs) -> RuleOutcome:
    if not inputs.model.chains:
        return Unknown(
            "Middleware stack could not be read.",
            noted=any("middleware" in item.lower() for item in inputs.model.limitations),
        )
    trusted = _of(inputs, "TrustedHostMiddleware")
    if not any(m.mount is None for m in trusted):  # a mounted app's TrustedHostMiddleware does not cover the root
        return [Violation("ASGI middleware stack", "No TrustedHostMiddleware: any Host header is accepted.")]
    message = 'TrustedHostMiddleware allows any host (allowed_hosts includes "*").'
    found = [_at(m, "TrustedHostMiddleware", message) for m in trusted if "any_host" in m.flags]
    return outcome(
        found,
        any("allowed_hosts" in m.unreadable for m in trusted),
        "TrustedHostMiddleware options could not be read.",
        noted=_middleware_noted(inputs, "TrustedHostMiddleware"),
    )


_proxy_any = _flagged(
    "ProxyHeadersMiddleware",
    lambda m: "trust_any_proxy" in m.flags,
    lambda m: "trusted_hosts" in m.unreadable,
    'ProxyHeadersMiddleware trusts forwarded headers from any client (trusted_hosts="*").',
)


RULES: tuple[SecurityRule, ...] = (
    SecurityRule(
        rule(
            "SEC-SESSION-002",
            "Session cookie should set the Secure flag",
            _SESSION_MANAGEMENT,
            "MEDIUM",
            "Reviews a production SessionMiddleware without https_only=True, which sends the signed session cookie "
            "over plain HTTP too, and flags an explicit https_only=False at LOW outside production.",
            "Pass https_only=True to SessionMiddleware when the app is served over HTTPS.",
            _SESSIONS,
        ),
        _session_insecure,
    ),
    SecurityRule(
        rule(
            "SEC-SESSION-004",
            "Review SameSite=None on the session cookie",
            _SESSION_MANAGEMENT,
            "LOW",
            'Reviews explicit same_site="none", which lets browsers attach the session cookie to cross-site requests, '
            "escalating to MEDIUM when https_only is off (False or omitted). An unset or omitted same_site, Lax and "
            "Strict are not findings.",
            "Keep None only for intentional cross-site delivery (for example embedded or SAML POST flows) with Secure "
            "and CSRF protection; otherwise use Lax or Strict.",
            _SESSIONS,
        ),
        _session_same_site,
    ),
    SecurityRule(
        rule(
            "SEC-SESSION-008",
            "Remember-me signing key should be sufficiently long",
            _SESSION_MANAGEMENT,
            "MEDIUM",
            "The SessionMiddleware secret_key signs every session cookie; a key shorter than 32 characters is easier"
            " to brute-force. Only its length is read.",
            "Use a random secret of at least 32 characters, loaded from the environment or a secret store.",
            _SESSIONS,
        ),
        _session_short_secret,
    ),
    SecurityRule(
        rule(
            "SEC-CORS-001",
            "CORS should not allow all origins",
            "CORS",
            "LOW",
            'CORSMiddleware allows any origin ("*") without credentials. This can be intentional for public data;'
            " credentialed cases belong to SEC-CORS-002.",
            'List the exact trusted origins in allow_origins instead of "*".',
            _CORS,
        ),
        _cors_wildcard,
    ),
    SecurityRule(
        rule(
            "SEC-CORS-002",
            "CORS must not combine wildcard origins with credentials",
            "CORS",
            "HIGH",
            'With allow_origins=["*"] and allow_credentials=True, Starlette reflects the request Origin: any site'
            " can make credentialed requests and read the responses.",
            "Never pair allow_credentials=True with a wildcard origin; list explicit origins.",
            _CORS,
        ),
        _cors_credentials,
    ),
    SecurityRule(
        rule(
            "SEC-CORS-006",
            "CORS should not allow broad origin patterns",
            "CORS",
            "LOW",
            "allow_origin_regex matches arbitrary hosts, which is a wildcard origin in disguise (worse with"
            " allow_credentials=True).",
            "Anchor the pattern to the trusted domains only.",
            _CORS,
        ),
        _cors_broad,
    ),
    SecurityRule(
        rule(
            "SEC-OAUTH-004",
            "JWT issuer and JWK endpoints should use HTTPS",
            "OAuth2 / JWT",
            "HIGH",
            "The OpenIdConnect scheme's discovery URL is plain HTTP to a non-loopback host: issuer metadata and keys"
            " can be tampered with in transit.",
            "Use an https:// openIdConnectUrl.",
            "https://fastapi.tiangolo.com/reference/security/#fastapi.security.OpenIdConnect",
        ),
        _insecure_urls(("openIdConnectUrl",), "OpenIdConnect"),
    ),
    SecurityRule(
        rule(
            "SEC-OAUTH-006",
            "OAuth2 client provider endpoints must use HTTPS",
            "OAuth2 / JWT",
            "HIGH",
            "An OAuth2 scheme declares an authorization, token or refresh URL over plain HTTP to a non-loopback host:"
            " codes and tokens travel in clear text.",
            "Use https:// for every OAuth2 flow URL.",
            _OAUTH,
        ),
        _insecure_urls(("authorizationUrl", "tokenUrl", "refreshUrl"), None),
    ),
    SecurityRule(
        rule(
            "SEC-FAPI-001",
            "Host header should be restricted to known hosts",
            "Transport and headers",
            "MEDIUM",
            'Without TrustedHostMiddleware (or with allowed_hosts=["*"]) any Host header is accepted, which enables'
            " host-header injection in generated URLs and cache poisoning.",
            "Add TrustedHostMiddleware with the exact host names the app serves.",
            _MIDDLEWARE,
        ),
        _host_header,
    ),
    SecurityRule(
        rule(
            "SEC-FAPI-003",
            "Proxy headers should be trusted only from known proxies",
            "Transport and headers",
            "MEDIUM",
            'ProxyHeadersMiddleware with trusted_hosts="*" lets any client set X-Forwarded-For and X-Forwarded-Proto,'
            " spoofing its address and the request scheme.",
            "Pass the proxy's address in trusted_hosts (or uvicorn --forwarded-allow-ips).",
            "https://www.uvicorn.org/deployment/#proxies-and-forwarded-headers",
        ),
        _proxy_any,
    ),
)

# judge the middleware stacks only, so a mounted application without readable routes hides nothing of the root's
MIDDLEWARE_RULES = frozenset(
    {
        "SEC-SESSION-002",
        "SEC-SESSION-004",
        "SEC-SESSION-008",
        "SEC-CORS-001",
        "SEC-CORS-002",
        "SEC-CORS-006",
        "SEC-FAPI-001",
        "SEC-FAPI-003",
    }
)
