"""Which middleware on a route's stack could refuse a request, decided once for every rule that asks."""

from __future__ import annotations

from sharpit.engine.spi import SecurityModel

_HTTP_MIDDLEWARE = "starlette.middleware.base.BaseHTTPMiddleware"
# full dotted names: an application's subclass, or its own class of the same name, may authenticate
_NEVER_AUTHENTICATE = frozenset(
    {
        "starlette.middleware.cors.CORSMiddleware",
        "starlette.middleware.gzip.GZipMiddleware",
        "starlette.middleware.httpsredirect.HTTPSRedirectMiddleware",
        "starlette.middleware.sessions.SessionMiddleware",
        "starlette.middleware.trustedhost.TrustedHostMiddleware",
        "uvicorn.middleware.proxy_headers.ProxyHeadersMiddleware",
    }
)


def unjudged_middleware(model: SecurityModel, chain: int) -> tuple[str, ...] | None:
    """The middleware of that stack whose checks cannot be seen; None: the stack was not read.

    A dispatch function is named instead of the ``BaseHTTPMiddleware`` that runs it.
    """
    if not 0 <= chain < len(model.chains):
        return None
    stack = model.chains[chain]
    names = [m.rpartition(".")[2] for m in stack.middleware if m not in _NEVER_AUTHENTICATE]
    if stack.dispatches:
        ran_by = _HTTP_MIDDLEWARE.rpartition(".")[2]
        names = [*stack.dispatches, *(name for name in names if name != ran_by)]
    return tuple(names)
