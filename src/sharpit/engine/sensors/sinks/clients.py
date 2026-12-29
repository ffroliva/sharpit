"""The URL sinks watched by name: the URLs that httpx, httpx2 and aiohttp are asked for.

These clients raise no audit event that names a URL. ``send`` of httpx is given the whole request before its host is
resolved. aiohttp puts the final URL together inside ``ClientSession``, and ``BaseConnector.connect`` is the first
function given it, once for each redirect. Every client is a watcher of its own: one that was renamed, or a coroutine
that cannot be watched beside another tool, leaves the others on.

``AsyncClient.send`` is such a coroutine. It calls the plain ``_build_request_auth`` with the same request, once and
before it sends anything, so that method is its stand-in. ``_transport_for_url`` is none: respx replaces it, and the
text a call was given is out of reach there. aiohttp has none for ``connect``: ``ClientRequest.update_host`` is called
before a client middleware can change the request, and for a proxy's request too.

A request is read only when it is exactly of the library's own type, and from its stored fields: no property, method or
``str()`` of it runs. The user name and password of a URL are left out before it is compared.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from sharpit.engine.sensors.sinks.checks import CheckGroup, GroupSpec
from sharpit.engine.sensors.sinks.url import MAX_FIRST_LINE, SEPARATOR, Url, bounded_parts, match_text_from_parts
from sharpit.engine.sensors.sinks.watch import Argument, StandIn, Watch, WatchHub, hub, library_argument, library_type

if TYPE_CHECKING:
    from types import FrameType

    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.sensors.rows import HandOver
    from sharpit.engine.sensors.sinks.matcher import SinkMatcher
    from sharpit.engine.sensors.sinks.values import Match

_HTTPX_PARTS = ("scheme", "userinfo", "host", "port", "path", "query", "fragment")
_field = object.__getattribute__  # what is stored, past any ``__getattribute__`` or ``__getattr__`` of the class
# the library's modules, and what its function that makes the watched call names the URL it was given
_GIVEN = {"httpx": ("httpx.", "url"), "httpx2": ("httpx2.", "url"), "aiohttp.connector": ("aiohttp.", "str_or_url")}

type _Parts = tuple[str, str, str]  # origin, path and query; an empty origin for a URL that names no host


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
    if type(scheme) is not str or type(host) is not str or type(path) is not str:
        return None
    if (port is not None and type(port) is not int) or (query is not None and type(query) is not str):
        return None
    if not scheme or not host:
        return "", path, query or ""
    if ":" in host:
        host = f"[{host}]"
    return (f"{scheme}://{host}" if port is None else f"{scheme}://{host}:{port}"), path, query or ""


def _aiohttp_url(request: object) -> _Parts | None:
    """The URL of an ``aiohttp.ClientRequest``, or None when this version stores it in a way not known here."""
    try:
        url = _field(request, "__dict__").get("url")
        if type(url) is not library_type("yarl", "URL"):
            return None
        scheme, netloc = _field(url, "_scheme"), _field(url, "_netloc")
        path, query = _field(url, "_path"), _field(url, "_query")
    except AttributeError:
        return None
    if type(scheme) is not str or type(netloc) is not str or type(path) is not str or type(query) is not str:
        return None
    if "@" in netloc:
        netloc = netloc.rpartition("@")[2]
    return (f"{scheme}://{netloc}" if scheme and netloc else ""), path, query


def _given_url(given: str) -> Url | None:
    """The URL a call was given as text. One without an origin keeps no target: what it was joined to is not known."""
    if "://" in given.partition("?")[0]:
        return Url.of(given)
    if given.startswith("//"):  # may name a user and a password
        return None
    path, _, query = given[:MAX_FIRST_LINE].partition("#")[0].partition("?")
    return Url.from_parts("", path, query, truncated=True)


def _client(name: str, watch: Watch) -> GroupSpec:
    unread = "its request or URL is of another type or layout"
    return GroupSpec(name, f"outbound URLs of {name}", "url", (watch,), unread)


def _httpx(library: str, client: str) -> GroupSpec:
    request = (Argument("request", library=(library, "Request")),)
    read = partial(_httpx_url, library)
    stand_in = StandIn(f"{client}._build_request_auth", "Client") if client == "AsyncClient" else None
    watch = Watch(library, f"{client}.send", read, request, requests_only=True, stand_in=stand_in)
    return _client(f"{library}.{client}", watch)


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
WATCHED = tuple(watch.name for spec in CLIENTS for watch in spec.watches)


class ClientSink(CheckGroup):
    """One client's watched function: its URL is matched against the request's values, never recorded by itself."""

    def __init__(self, spec: GroupSpec, matcher: SinkMatcher, rows: HandOver, watch_hub: WatchHub = hub) -> None:
        super().__init__(spec, matcher.context_id, rows, watch_hub.recheck, matcher.gaps)
        self._matcher = matcher
        self._given = _GIVEN[spec.watches[0].module]

    def seen(
        self,
        watch: Watch,
        values: tuple[Any, ...],
        caller: FrameType | None,
        request: Any,  # a RequestInfo: every watch here is ``requests_only``
    ) -> None:
        # ported: RestClientTraceInterceptor.checkRequestInput and RequestInputSinks.url: before the call is made
        matcher = self._matcher
        if not matcher.enabled:
            return
        read: _Parts | None = watch.read(*values)
        if read is None or SEPARATOR in read[0]:
            self.unread(caller)
            return
        origin, path, query = read
        if not origin:
            return
        text = f"{origin}{SEPARATOR}{path}{SEPARATOR}{query}"
        if (
            "=" not in query
            or "%" in text
            or "&" in text
            or "+" in text
            or len(text) > MAX_FIRST_LINE
            or text.count(SEPARATOR) != 2
        ):  # something to cut, decode or split
            *kept, cut = bounded_parts(origin, path, query)
            if cut:
                matcher.missed(request, "urlsCut")
            text = match_text_from_parts(*kept)
        match = matcher.match_trusted(request, text, "url")
        if match.names:
            origin, path, query, cut = bounded_parts(origin, path, query)
            self._report(request, Url.from_parts(origin, path, query, truncated=cut), text, match)
        if matcher.plain(request.id):
            return
        given = library_argument(caller, *self._given)
        if given is None or given in f"{origin}{path}?{query}":
            return
        # the library resolved dot segments, encoded a host or dropped a port: the text it was given is compared too
        if (asked := _given_url(given)) is None:
            matcher.missed(request, "unread")
        else:
            self._report(request, asked, asked.text, matcher.match_trusted(request, asked.text, "url"), match.names)

    def _report(self, request: RequestInfo, url: Url, text: str, match: Match, reported: tuple[str, ...] = ()) -> None:
        """One row for each matched parameter that is not ``reported`` yet."""
        rows = self._matcher.check_url(url, request, match, matched_text=text)
        names = [name for name in match.names if name not in match.redact_only]  # those with a row
        for name, row in zip(names, rows, strict=False):  # no rows at all for a text seen before
            if name not in reported:
                self._matcher.hand_over(dict(row))
