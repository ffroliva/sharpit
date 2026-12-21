"""AI and agentic rules (BootUI ``AgenticSecurityRules``): a public AI chat or MCP endpoint.

Only the route half of BootUI's four rules maps onto a Python application. The rule reads route paths and the
security model the other rules read; nothing is called and no file is opened.
"""

from __future__ import annotations

from sharpit.engine.collectors.security import (
    Inputs,
    RuleOutcome,
    SecurityRule,
    Violation,
    outcome,
    route_label,
    rule,
)
from sharpit.engine.spi import SecuredRoute

_OWASP = "https://genai.owasp.org/"
_CHAT_ROOTS = ("/ai", "/api/ai", "/chat", "/api/chat", "/assistant")
_MOUNT_SUFFIX = "/{path}"  # the adapter's path for a mount row (``/mcp/{path}``): the mount's own path is classified
_UNKNOWN = "Authentication of an AI or MCP route could not be fully determined."


def _surface(path: str) -> str | None:
    """BootUI ``SpringAgenticSecurityCollector.classifyAiRoute``: the kind of AI surface a path names, if any."""
    lower = path.lower()
    if lower == "/mcp" or lower.startswith("/mcp/") or lower.endswith("/mcp"):
        return "MCP"
    if any(lower == root or lower.startswith(f"{root}/") for root in _CHAT_ROOTS):
        return "AI chat"
    return None


def _candidates(inputs: Inputs) -> list[tuple[SecuredRoute, str]]:
    """Route handlers and unreadable mounts whose path names an AI chat or MCP surface."""
    found: list[tuple[SecuredRoute, str]] = []
    for route in inputs.model.routes:
        if not (route.methods or route.opaque):
            continue  # a mount served as is (static files) is no AI endpoint
        kind = _surface(route.path if route.methods else route.path.removesuffix(_MOUNT_SUFFIX))
        if kind is not None:
            found.append((route, kind))
    return found


def _applies(inputs: Inputs) -> bool:
    return bool(_candidates(inputs))


def _public(inputs: Inputs) -> RuleOutcome:
    model = inputs.model
    # an authentication middleware, or middleware stacks that were not read, may guard a route no scheme names
    guarded_elsewhere = bool(model.auth_backends) or not model.chains
    unknown = guarded_elsewhere
    found: list[Violation] = []
    for route, kind in _candidates(inputs):
        if any(scheme.auto_error for scheme in route.schemes):
            continue
        if route.opaque or route.unknown_dependency or route.unchecked_dependency or route.schemes:
            unknown = True  # an unreadable guard, or only optional schemes: not proof of a public route
        elif not guarded_elsewhere:
            label = route_label(route)
            found.append(Violation(label, f"{label} ({kind}) permits unauthenticated access."))
    return outcome(found, unknown, _UNKNOWN)


RULES: tuple[SecurityRule, ...] = (
    SecurityRule(
        rule(
            "SEC-AI-001",
            "Publicly accessible AI or MCP endpoint",
            "AI & Agentic Security",
            "HIGH",
            "An application AI chat or Model Context Protocol (MCP) endpoint is reachable without authentication,"
            " exposing model quota, prompts, or connected tools to anonymous callers.",
            "Require authentication and explicit role/scope authorization on all AI and MCP routes.",
            _OWASP,
        ),
        _public,
        applies=_applies,
    ),
)
