"""Shared journal event classification and route-label helpers (no profile/timeline imports)."""

from __future__ import annotations

from collections.abc import Mapping

from sharpit.engine.capture.routes import route_of

RESPONSE_ENDED_AT = "responseEndedAt"
CALL_ENDED_AT = "callEndedAt"
DEPENDENCY_EXIT_AT = "dependencyExitAt"
AFTER_RESPONSE_ERROR = "afterResponseError"
AFTER_RESPONSE_ERROR_ORIGIN = "afterResponseErrorOrigin"
ORIGIN_BACKGROUND_TASK = "background-task"
ORIGIN_YIELD_DEPENDENCY = "yield-dependency"
ORIGIN_DETACHED_TASK = "detached-task"


def text_or_none(value: object) -> str | None:
    """Return ``value`` if it is a non-empty ``str``, else ``None``."""
    return value if isinstance(value, str) and value else None


def monotonic_ns(event: Mapping[str, object], key: str) -> int | None:
    """Return a non-negative integer nanosecond timestamp at ``key``, else ``None``."""
    value = event.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def response_ended_at(event: Mapping[str, object]) -> int | None:
    """Monotonic ``perf_counter_ns`` of the last response body byte on an ``http`` event, else ``None``."""
    return monotonic_ns(event, RESPONSE_ENDED_AT)


def call_ended_at(event: Mapping[str, object]) -> int | None:
    """Monotonic ``perf_counter_ns`` when the ASGI call returned on an ``http`` event, else ``None``."""
    return monotonic_ns(event, CALL_ENDED_AT)


def dependency_exit_at(event: Mapping[str, object]) -> int | None:
    """Monotonic ``perf_counter_ns`` when FastAPI ``yield`` dependency teardown began, else ``None``."""
    return monotonic_ns(event, DEPENDENCY_EXIT_AT)


def http_route(event: Mapping[str, object]) -> str | None:
    """Return the normalized ``METHOD /route`` label for an HTTP event."""
    route = text_or_none(event.get("route"))
    if route is not None and route.strip():
        return route.strip()
    if any(isinstance(event.get(k), str) for k in ("method", "path", "routeTemplate")):
        method = str(event.get("method") or "UNKNOWN").strip().upper()
        raw_tpl = event.get("routeTemplate")
        template = raw_tpl if isinstance(raw_tpl, str) else None
        raw_path = event.get("path")
        path = raw_path if isinstance(raw_path, str) else "/"
        label, _ = route_of(template, path)
        return f"{method} {label}"
    return None


def opens_execution(event: Mapping[str, object]) -> bool:
    """Whether ``event`` opens a non-HTTP execution (scheduled, inbound message, or inbound WebSocket message)."""
    source = event.get("source")
    if source == "scheduled":
        return True
    if source == "messaging":
        return not event.get("sent")
    if source == "websocket":
        return bool(event.get("inbound")) and event.get("kind") == "MESSAGE"
    return False
