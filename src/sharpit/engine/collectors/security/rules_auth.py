"""Authentication, authorization and CSRF rules (BootUI ``SecurityRules`` rows, plus SEC-FAPI-002/4/5)."""

from __future__ import annotations

from collections.abc import Callable

from sharpit.engine.collectors.security import (
    UNSAFE_METHODS,
    Inputs,
    RuleOutcome,
    SecurityRule,
    Violation,
    chain_has,
    outcome,
    route_label,
    rule,
    simple,
    with_unseen,
)
from sharpit.engine.collectors.security.rules_common import _production_only
from sharpit.engine.routeguards import unjudged_middleware
from sharpit.engine.spi import SecuredRoute, is_opaque_mount_limitation

_SECURITY = "https://fastapi.tiangolo.com/tutorial/security/"
_CSRF = "https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html"


def _required(route: SecuredRoute) -> list[str]:
    return [simple(s.type_name) for s in route.schemes if s.auto_error]


def _secured(route: SecuredRoute) -> bool:
    return bool(_required(route))


def _api_routes(inputs: Inputs) -> list[SecuredRoute]:
    """Known route handlers (a mount row has no methods; an opaque row cannot be classified)."""
    return [r for r in inputs.model.routes if r.methods and not r.opaque]


def _unsafe(route: SecuredRoute) -> bool:
    return bool(UNSAFE_METHODS.intersection(route.methods))


def _has_middleware_limitation(inputs: Inputs) -> bool:
    return any("middleware" in item.lower() for item in inputs.model.limitations)


def _has_route_limitation(inputs: Inputs) -> bool:
    return any(
        is_opaque_mount_limitation(item) or item.startswith(("Route ", "Included router "))
        for item in inputs.model.limitations
    )


def _csrf_protected(inputs: Inputs, route: SecuredRoute) -> bool | None:
    chains = inputs.model.chains
    if not (0 <= route.chain < len(chains)):
        return None
    return any("csrf" in simple(m).lower() for m in chains[route.chain].middleware)


def _without_https(scheme: str) -> Callable[[Inputs], RuleOutcome]:
    def check(inputs: Inputs) -> RuleOutcome:
        found: list[Violation] = []
        unknown = False
        for r in _api_routes(inputs):
            if scheme not in _required(r):
                continue
            if not (0 <= r.chain < len(inputs.model.chains)):
                unknown = True
            elif not chain_has(inputs.model, r.chain, "HTTPSRedirectMiddleware"):
                found.append(
                    Violation(
                        route_label(r),
                        f"{route_label(r)} requires {scheme} and its middleware stack has no HTTPSRedirectMiddleware.",
                    )
                )
        return outcome(
            found,
            unknown,
            "Middleware stack could not be read to check HTTPS enforcement.",
            noted=_has_middleware_limitation(inputs),
        )

    return _production_only(check)


def _unsecured_writes(inputs: Inputs) -> RuleOutcome:
    routes = _api_routes(inputs)
    any_secured = any(_secured(r) or r.unknown_dependency for r in routes)
    found = (
        [
            Violation(route_label(r), f"{route_label(r)} changes state with no security dependency.")
            for r in routes
            if _unsafe(r) and not r.schemes and not r.unknown_dependency
        ]
        if any_secured
        else []
    )
    unknown_write = any(_unsafe(r) and r.unknown_dependency and not _secured(r) for r in routes)
    has_opaque = any(r.opaque for r in inputs.model.routes)
    return outcome(
        found,
        has_opaque or unknown_write,
        "Route security could not be fully determined from custom dependencies or opaque routes.",
        noted=not unknown_write and has_opaque and _has_route_limitation(inputs),
    )


def _blanket_permit_all(inputs: Inputs) -> RuleOutcome:
    model = inputs.model
    routes = _api_routes(inputs)
    if model.auth_backends or any(r.schemes for r in routes):
        return []
    has_opaque = any(r.opaque for r in model.routes)
    has_custom = any(r.unknown_dependency for r in routes)
    unread_chains = not model.chains
    unseen = [name for r in routes for name in unjudged_middleware(model, r.chain) or ()]
    unknown = has_opaque or has_custom or unread_chains or bool(unseen)
    found = (
        [
            Violation(
                "application",
                f"None of the {len(routes)} routes requires a security scheme or a custom dependency, and no"
                " AuthenticationMiddleware is installed.",
            )
        ]
        if routes and not unknown
        else []
    )
    noted = not (has_custom or unseen) and (
        (has_opaque and _has_route_limitation(inputs)) or (unread_chains and _has_middleware_limitation(inputs))
    )
    reason = with_unseen("Complete structural authorization coverage is unavailable.", unseen)
    return outcome(found, unknown, reason, noted=noted)


def _csrf_route_outcome(
    inputs: Inputs, route: SecuredRoute, test: Callable[[Inputs, SecuredRoute], bool | None], why: str
) -> Violation | bool:
    """One unsafe route's CSRF outcome: ``Violation``, ``True`` (unknown) or ``False`` (not applicable/protected)."""
    applies = test(inputs, route)
    if applies is None:
        return True
    if not applies:
        return False
    protected = _csrf_protected(inputs, route)
    if protected is None:
        return True
    return (
        False
        if protected
        else Violation(route_label(route), f"{route_label(route)} {why} and no CSRF middleware is on its stack.")
    )


def _csrf(test: Callable[[Inputs, SecuredRoute], bool | None], why: str) -> Callable[[Inputs], RuleOutcome]:
    def check(inputs: Inputs) -> RuleOutcome:
        found: list[Violation] = []
        unknown = False
        for r in _api_routes(inputs):
            if not _unsafe(r):
                continue
            item = _csrf_route_outcome(inputs, r, test, why)
            if isinstance(item, Violation):
                found.append(item)
            elif item:
                unknown = True
        return outcome(
            found,
            unknown,
            "Middleware stack could not be read to check for CSRF protection.",
            noted=_has_middleware_limitation(inputs),
        )

    return check


def _cookie_credentials(inputs: Inputs, route: SecuredRoute) -> bool | None:
    if "APIKeyCookie" in _required(route):
        return True
    if not (0 <= route.chain < len(inputs.model.chains)):
        return None
    return chain_has(inputs.model, route.chain, "SessionMiddleware")


def _public_openapi(inputs: Inputs) -> list[Violation]:
    url = inputs.facts.openapi_url
    secured = [r for r in _api_routes(inputs) if _required(r)]
    if url is None or not secured:
        return []
    message = f"The OpenAPI schema at {url} is public while {len(secured)} route(s) require a security scheme."
    return [Violation(url, message)]


def _optional_only(inputs: Inputs) -> list[Violation]:
    return [
        Violation(route_label(r), f"{route_label(r)} has only optional security schemes (auto_error=False).")
        for r in _api_routes(inputs)
        if r.schemes and not _required(r) and not r.unknown_dependency  # an optional scheme always marks unchecked
    ]


def _mixed_schemes(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for r in _api_routes(inputs):
        kinds = sorted(set(_required(r)))
        if len(kinds) > 1:
            found.append(Violation(route_label(r), f"{route_label(r)} requires {' and '.join(kinds)}."))
    return found


RULES: tuple[SecurityRule, ...] = (
    SecurityRule(
        rule(
            "SEC-AUTH-007",
            "HTTP Basic authentication should run only over HTTPS",
            "Authentication",
            "HIGH",
            "HTTP Basic sends the password with every request; without TLS it is readable on the wire.",
            "Serve the app over HTTPS only: add HTTPSRedirectMiddleware or enforce TLS at the proxy, and prefer"
            " token-based schemes.",
            "https://fastapi.tiangolo.com/advanced/security/http-basic-auth/",
        ),
        _without_https("HTTPBasic"),
    ),
    SecurityRule(
        rule(
            "SEC-AUTH-010",
            "Form login should run only over HTTPS",
            "Authentication",
            "HIGH",
            "OAuth2PasswordBearer routes accept a username and password form at the token URL; without TLS the"
            " credentials are readable on the wire.",
            "Serve the token endpoint over HTTPS only: add HTTPSRedirectMiddleware or enforce TLS at the proxy.",
            "https://fastapi.tiangolo.com/tutorial/security/simple-oauth2/",
        ),
        _without_https("OAuth2PasswordBearer"),
    ),
    SecurityRule(
        rule(
            "SEC-AUTHZ-001",
            "Every filter chain should enforce authorization",
            "Authorization",
            "INFO",
            "A state-changing route has no security dependency while other routes of the app require one. Public"
            " write endpoints are sometimes intended; this is a review prompt.",
            "Add the app's security dependency to the route (Depends/Security), or document why it is public.",
            _SECURITY,
        ),
        _unsecured_writes,
    ),
    SecurityRule(
        rule(
            "SEC-AUTHZ-002",
            "Avoid blanket permitAll authorization",
            "Authorization",
            "HIGH",
            "No route requires a security scheme or a custom dependency and no AuthenticationMiddleware is installed:"
            " every route answers anonymous requests.",
            "Protect non-public routes with a fastapi.security scheme dependency or an authentication middleware.",
            _SECURITY,
        ),
        _blanket_permit_all,
    ),
    SecurityRule(
        rule(
            "SEC-CSRF-001",
            "CSRF protection should stay on for browser-automatic credentials",
            "CSRF",
            "HIGH",
            "A state-changing route is authenticated by a cookie the browser sends automatically (APIKeyCookie or"
            " SessionMiddleware) and no CSRF middleware is on its stack.",
            "Add a CSRF middleware (for example starlette-csrf) or require a header-borne credential on unsafe"
            " methods.",
            _CSRF,
        ),
        _csrf(_cookie_credentials, "reads a browser-sent cookie credential"),
    ),
    SecurityRule(
        rule(
            "SEC-CSRF-002",
            "CSRF protection should stay on for HTTP Basic authentication",
            "CSRF",
            "MEDIUM",
            "Browsers resend cached HTTP Basic credentials automatically; a state-changing route behind HTTPBasic with"
            " no CSRF middleware can be triggered cross-site.",
            "Add a CSRF middleware or move browser clients to a token in a request header.",
            _CSRF,
        ),
        _csrf(lambda _i, r: "HTTPBasic" in _required(r), "requires HTTPBasic"),
    ),
    SecurityRule(
        rule(
            "SEC-FAPI-002",
            "API documentation should not be public while the API is secured",
            "Configuration",
            "LOW",
            "The OpenAPI schema (and the docs pages built on it) is served without authentication while routes"
            " require a security scheme: the API surface is described to anonymous callers.",
            "Set openapi_url=None outside development, or serve the docs behind the same security dependency.",
            "https://fastapi.tiangolo.com/how-to/conditional-openapi/",
        ),
        _public_openapi,
    ),
    SecurityRule(
        rule(
            "SEC-FAPI-004",
            "Optional security schemes should not be a route's only check",
            "Authorization",
            "INFO",
            "Every security scheme on the route has auto_error=False and nothing else guards it: an anonymous request"
            " reaches the endpoint with no credentials.",
            "Check the optional credential inside the endpoint, or use auto_error=True.",
            _SECURITY,
        ),
        _optional_only,
    ),
    SecurityRule(
        rule(
            "SEC-FAPI-005",
            "A route should not mix authentication schemes",
            "Authentication",
            "INFO",
            "The route requires schemes of more than one kind; each one must succeed, which is rarely intended and"
            " easy to misconfigure.",
            "Pick one authentication scheme per route, or combine them in one dependency that accepts either.",
            _SECURITY,
        ),
        _mixed_schemes,
    ),
)
