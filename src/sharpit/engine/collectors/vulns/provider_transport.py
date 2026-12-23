"""HTTP transport for vulnerability providers whose requests carry a credential (port of BootUI ``ScanDeadline``'s
``parseSafeBaseUri``, ``resolvePath`` and ``sendBounded``).

A credential goes to the configured origin only: over a verified TLS connection, or to a loopback address. No redirect
is followed (the default of BootUI's ``HttpClient`` as well) and no proxy is used. A failure is a fixed text: it holds
no address, no header and no byte of the answer.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any, Literal, cast
from urllib.parse import quote, unquote, urlencode, urlsplit

from sharpit.engine.capture.correlation import internal
from sharpit.engine.collectors.vulns.deadline import RequestBudget, ScanDeadline
from sharpit.engine.collectors.vulns.provider import DEFAULT_REQUEST_TIMEOUT
from sharpit.settings_registry import safe_base_uri

CREDENTIALED_BASE_URI_RULE = (
    "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
)
Kind = Literal[
    "address", "connect", "deadline", "malformed", "redirect", "status", "timeout", "tls", "too-large", "transport"
]
_PATH = re.compile(r"/(?!/)(?:[A-Za-z0-9\-._~:/@!$&'()*+,;=]|%[0-9A-Fa-f]{2})*")
_NOT_A_HEADER_VALUE = re.compile(r"[^\x20-\x7e\xa0-\xff]")
_REDIRECTS = (301, 302, 303, 307, 308)
_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
_TEXTS: dict[Kind, str] = {
    "address": "{what} was not sent: its address is not below the configured base URI.",
    "connect": "{what} failed: the server could not be reached.",
    "deadline": "{what} was cut short: the scan deadline was reached.",
    "malformed": "{what} did not return the expected JSON.",
    "redirect": "{what} was redirected (HTTP {status}). sharpit does not follow a redirect with a credential: "
    "set the base URI to the final address.",
    "status": "{what} returned HTTP {status}.",
    "timeout": "{what} failed: no complete answer in time.",
    "tls": "{what} failed: no verified TLS connection. For a private certificate authority, set SSL_CERT_FILE to its "
    "certificate file.",
    "too-large": "{what} returned more than {limit} bytes.",
    "transport": "{what} failed: the connection broke.",
}


class ProviderHttpError(Exception):
    """A provider request failed. ``str()`` is a fixed text; ``status`` is set when the server answered."""

    def __init__(self, status: int | None, kind: Kind, message: str) -> None:
        super().__init__(status, kind, message)
        self.status = status
        self.kind: Kind = kind

    def __str__(self) -> str:
        return self.args[2]


class _Refused(Exception):
    """A failure on its way out of the block that still holds the request and the answer."""

    def __init__(self, kind: Kind, status: int | None = None, *, connected: bool = True) -> None:
        super().__init__(kind)
        self.kind: Kind = kind
        self.status = status
        self.connected = connected


def parse_credentialed_base_uri(text: str | None) -> str | None:
    """BootUI ``parseSafeBaseUri``, for a server that is sent a credential: ``http`` only to a loopback address."""
    try:
        parts = urlsplit(safe_base_uri(text))
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme != "https" and not _is_loopback(parts.hostname or ""):
        return None
    return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    # an IPv4-mapped address is a loopback address or not, depending on the Python version: it is refused
    return address.is_loopback if isinstance(address, IPv4Address) else address == IPv6Address("::1")


class _TimedStream(io.RawIOBase):
    """A socket's incoming bytes, status line and headers included; no read waits longer than ``left()``."""

    def __init__(self, sock: Any, left: Callable[[], float]) -> None:
        self._sock = sock
        self._left = left
        self._stream = sock.makefile("rb", buffering=0)

    def makefile(self, _mode: str) -> io.BufferedReader:
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(self._left())
        return self._stream.readinto(buffer)

    def close(self) -> None:
        self._stream.close()
        super().close()


class _Handler(urllib.request.AbstractHTTPHandler):
    def __init__(self, context: Any, left: Callable[[], float]) -> None:
        super().__init__()
        self._context = context
        self._left = left

    def _connection(self, connection_class: Callable[..., http.client.HTTPConnection]) -> Any:
        def respond(sock: Any, **options: Any) -> http.client.HTTPResponse:
            return http.client.HTTPResponse(cast("Any", _TimedStream(sock, self._left)), **options)

        def connect(host: str, **options: Any) -> http.client.HTTPConnection:
            connection = connection_class(host, **options)
            cast("Any", connection).response_class = respond
            return connection

        return connect

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._connection(http.client.HTTPConnection), req)

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._connection(http.client.HTTPSConnection), req, context=self._context)

    http_request = https_request = urllib.request.AbstractHTTPHandler.do_request_


class ProviderTransport:
    """Sends ``headers`` to ``base_uri`` and nowhere else; built for one scan and its deadline."""

    def __init__(
        self,
        base_uri: str,
        headers: Mapping[str, str],
        deadline: ScanDeadline,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        base = parse_credentialed_base_uri(base_uri)
        if base is None:
            raise ValueError(CREDENTIALED_BASE_URI_RULE)
        if any(_NOT_A_HEADER_VALUE.search(value) for value in headers.values()):
            raise ValueError("A credential contains a character that an HTTP header cannot carry.")
        credentials = dict(headers)

        # a closure, not an attribute: ``vars()``, a debugger's object view and ``pickle`` do not reach the values
        def request(method: str, target: str, data: bytes | None) -> urllib.request.Request:
            content = {} if data is None else {"Content-Type": "application/json"}
            sent = {"Accept": "application/json", **content, **credentials}
            return urllib.request.Request(base + target, data=data, headers=sent, method=method)  # noqa: S310

        self._request = request
        self._secure = base.startswith("https:")
        self._context: Any = None
        self._deadline = deadline
        self._timeout = timeout

    def get_json(
        self,
        path: str,
        query: Mapping[str, str | int] | None,
        max_bytes: int,
        what: str,
        *,
        expect: type[dict[str, Any]] | type[list[Any]] = dict,
    ) -> Any:
        """The JSON object (or list, with ``expect=list``) at ``path``; ``what`` names the request in a failure."""
        target = path + ("?" + urlencode(query, quote_via=quote) if query else "")
        return self._json("GET", path, target, None, max_bytes, what, expect)

    def send_json(
        self,
        method: str,
        path: str,
        body: object,
        max_bytes: int,
        what: str,
        *,
        expect: type[dict[str, Any]] | type[list[Any]] = dict,
    ) -> Any:
        return self._json(method, path, path, json.dumps(body).encode("utf-8"), max_bytes, what, expect)

    def _json(
        self, method: str, path: str, target: str, data: bytes | None, max_bytes: int, what: str, expect: type
    ) -> Any:
        try:
            if not _PATH.fullmatch(path) or {".", ".."} & set(unquote(path).split("/")):
                raise _Refused("address")
            return self._exchange(self._request(method, target, data), max_bytes, expect)
        except _Refused as refusal:
            kind, status, connected = refusal.kind, refusal.status, refusal.connected
        text = _TEXTS[kind].format(what=what, status=status, limit=max_bytes)
        if not connected and any(map(os.environ.get, _PROXY_VARIABLES)):
            text += " A proxy variable is set, and sharpit does not use a proxy for requests with a credential."
        # raised outside the handler: a chained exception would carry the request, the address and the answer
        raise ProviderHttpError(status, kind, text)

    def _exchange(self, request: urllib.request.Request, max_bytes: int, expect: type) -> Any:
        """One request (BootUI ``sendBounded``). The budget bounds the whole answer, from status line to last byte.

        Connecting, the TLS handshake and sending each have it as their socket timeout, and a host name lookup has no
        limit of its own, so the total can exceed the budget before the answer starts.
        """
        try:
            budget = self._deadline.request_budget(self._timeout)
        except TimeoutError:
            raise _Refused("deadline") from None
        end = time.monotonic() + budget.timeout

        def left() -> float:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            return remaining

        # a bare director: ``build_opener`` would add the redirect handler and the environment's proxies
        opener = urllib.request.OpenerDirector()
        opener.add_handler(_Handler(self._verifying_context(), left))
        try:
            with internal(), opener.open(request, timeout=budget.timeout) as response:
                return _read_json(response, max_bytes, expect)
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise self._refusal(error, budget) from None

    def _verifying_context(self) -> Any:
        """The transport's own context: a host may have switched off the checks of ``urllib``'s default one."""
        if self._secure and self._context is None:
            context = ssl.create_default_context()
            if not context.check_hostname:  # the host replaced the factory itself
                raise _Refused("tls")
            self._context = context
        return self._context

    def _refusal(self, error: Exception, budget: RequestBudget) -> _Refused:
        connected = not isinstance(error, urllib.error.URLError)  # urllib wraps the failures up to the sent request
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        timed_out = isinstance(reason, TimeoutError)
        if self._deadline.check_expired() or (timed_out and budget.capped_by_deadline):
            self._deadline.mark_expired()
            return _Refused("deadline", connected=connected)
        if connected:
            return _Refused("timeout" if timed_out else "transport")
        if type(reason).__module__ in ("ssl", "_ssl"):
            return _Refused("tls")
        return _Refused("connect", connected=False)


def _read_json(response: http.client.HTTPResponse, max_bytes: int, expect: type) -> Any:
    status = response.status
    if status in _REDIRECTS:
        raise _Refused("redirect", status)
    if not 200 <= status < 300:
        raise _Refused("status", status)
    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise _Refused("too-large")
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, expect):
        raise _Refused("malformed")
    return value
