"""The URL sinks watched by name: the URLs that httpx, httpx2 and aiohttp are asked for.

These clients raise no audit event that names a URL. ``send`` of httpx is given the whole request before its host is
resolved. aiohttp puts the final URL together inside ``ClientSession``, and ``BaseConnector.connect`` is the first
function given it, once for each redirect. Every client is a watcher of its own: one that was renamed, or a coroutine
that cannot be watched beside another tool, leaves the others on.

A request is read only when it is exactly of the library's own type, and from its stored fields: no property, method or
``str()`` of it runs. The user name and password of a URL are left out before it is compared.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from sharpit.engine.sensors.sinks.checks import CheckGroup, GroupSpec
from sharpit.engine.sensors.sinks.url import SEPARATOR, Url, bounded_parts, match_text_from_parts
from sharpit.engine.sensors.sinks.watch import Argument, Watch, WatchHub, hub, library_type

if TYPE_CHECKING:
    from types import FrameType

    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.sensors.rows import HandOver
    from sharpit.engine.sensors.sinks.matcher import SinkMatcher

_HTTPX_PARTS = ("scheme", "userinfo", "host", "port", "path", "query", "fragment")
_field = object.__getattribute__  # what is stored, past any ``__getattribute__`` or ``__getattr__`` of the class


type _Parts = tuple[str, str, str]  # origin, path and query; an empty origin for a URL that names no host


def _parts(scheme: object, netloc: object, path: object, query: object) -> _Parts | None:
    if type(scheme) is not str or type(netloc) is not str or type(path) is not str:
        return None
    if query is not None and type(query) is not str:
        return None
    return (f"{scheme}://{netloc}" if scheme and netloc else ""), path, query or ""


def _httpx_url(library: str, request: object) -> _Parts | None:
    """The URL of an ``httpx.Request``, or None when this version stores it in a way not known here."""
    try:
        url = _field(request, "__dict__").get("url")
        if type(url) is not library_type(library, "URL"):
            return None
        parts = _field(url, "__dict__").get("_uri_reference")
        # by name: a moved field would show the password
        if type(parts)._fields != _HTTPX_PARTS:  # pyright: ignore[reportUnknownMemberType]
            return None
    except AttributeError:
        return None
    scheme, _, host, port, path, query, _ = parts
    if type(host) is not str or (port is not None and type(port) is not int):
        return None
    name = f"[{host}]" if ":" in host else host
    return _parts(scheme, name if port is None else f"{name}:{port}", path, query)


def _aiohttp_url(request: object) -> _Parts | None:
    """The URL of an ``aiohttp.ClientRequest``, or None when this version stores it in a way not known here."""
    try:
        url = _field(request, "__dict__").get("url")
        if type(url) is not library_type("yarl", "URL"):
            return None
        netloc = _field(url, "_netloc")
        if type(netloc) is str and "@" in netloc:
            netloc = netloc.rpartition("@")[2]
        return _parts(_field(url, "_scheme"), netloc, _field(url, "_path"), _field(url, "_query"))
    except AttributeError:
        return None


def _client(name: str, watch: Watch) -> GroupSpec:
    unread = "its request or URL is of another type or layout"
    return GroupSpec(name, f"outbound URLs of {name}", "url", (watch,), unread)


def _httpx(library: str, client: str) -> GroupSpec:
    request = (Argument("request", library=(library, "Request")),)
    read = partial(_httpx_url, library)
    return _client(f"{library}.{client}", Watch(library, f"{client}.send", read, request, requests_only=True))


CLIENTS = (
    *(_httpx(library, client) for library in ("httpx", "httpx2") for client in ("Client", "AsyncClient")),
    _client(
        "aiohttp.ClientSession",
        Watch(
            "aiohttp.connector",
            "BaseConnector.connect",
            _aiohttp_url,
            (Argument("req", library=("aiohttp.client_reqrep", "ClientRequest")),),
            requests_only=True,
        ),
    ),
)


class ClientSink(CheckGroup):
    """One client's watched function: its URL is matched against the request's values, never recorded by itself."""

    def __init__(self, spec: GroupSpec, matcher: SinkMatcher, rows: HandOver, watch_hub: WatchHub = hub) -> None:
        super().__init__(spec, matcher.context_id, rows, watch_hub.recheck)
        self._matcher = matcher

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None:
        # ported: RestClientTraceInterceptor.checkRequestInput and RequestInputSinks.url: before the call is made
        matcher = self._matcher
        if request is None or not matcher.enabled:
            return
        read: _Parts | None = watch.read(*values)
        if read is None:
            self.unread(caller)
            return
        if not read[0] or SEPARATOR in read[0]:
            return
        origin, path, query, cut = bounded_parts(*read)
        text = match_text_from_parts(origin, path, query)
        match = matcher.match_trusted(request, text, "url")
        if match.names:
            parsed = Url.from_parts(origin, path, query, truncated=cut)
            for row in matcher.check_url(parsed, request, match, matched_text=text):
                matcher.hand_over(dict(row))
