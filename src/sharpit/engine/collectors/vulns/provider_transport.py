"""HTTP transport for vulnerability providers whose requests carry a credential (port of BootUI ``ScanDeadline``'s
``parseSafeBaseUri``, ``resolvePath`` and ``sendBounded``).

A credential goes to the configured origin only: over a verified TLS connection, or to a loopback address. No redirect
is followed (the default of BootUI's ``HttpClient`` as well) and no proxy is used. A failure is a fixed text: it holds
no address, no header and no byte of the answer. In an answer, the credential is replaced in every text before anything
else reads it: a text that is cut or taken apart later would keep a part of it.

``time_limit`` and ``timed_opener`` give the OSV and EPSS requests, which carry no credential, the same total limit.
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
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any, Literal, cast
from urllib.parse import quote, unquote, urlencode, urlsplit

from sharpit.engine.capture.correlation import internal
from sharpit.engine.collectors.vulns.deadline import DEFAULT_REQUEST_TIMEOUT, RequestBudget, ScanDeadline
from sharpit.settings_registry import safe_base_uri

CREDENTIALED_BASE_URI_RULE = (
    "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
)
Kind = Literal[
    "address",
    "cleartext",
    "connect",
    "deadline",
    "malformed",
    "redirect",
    "status",
    "timeout",
    "tls",
    "too-large",
    "transport",
]
# what no path holds: a character no path has, or a percent sign that starts no escape
_NOT_A_PATH = re.compile(r"[^A-Za-z0-9\-._~:/@!$&'()*+,;=%]|%(?![0-9A-Fa-f]{2})")
_SEPARATOR = re.compile(r"[/\\]")
_MAX_ENCODINGS = 5  # a path still encoded after so many rounds is refused
_READ_SIZE = 64 * 1024
_NOT_A_HEADER_VALUE = re.compile(r"[^\x20-\x7e\xa0-\xff]")
_AUTH_SCHEME = re.compile(r"\A(?:Basic|Bearer|token) +", re.IGNORECASE)
_SURROGATE = re.compile("[\ud800-\udfff]")  # left alone by ``json``, and no answer of the console can carry it
_HIDDEN = "******"
_COUNT = re.compile(r"\d{1,18}", re.ASCII)
_REDIRECTS = (301, 302, 303, 307, 308)
_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
_TEXTS: dict[Kind, str] = {
    "address": "{what} was not sent: its address is not below the configured base URI.",
    "cleartext": "{what} was not sent. " + CREDENTIALED_BASE_URI_RULE,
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


def is_header_value(text: str) -> bool:
    """Whether an HTTP header can carry ``text``."""
    return _NOT_A_HEADER_VALUE.search(text) is None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    # an IPv4-mapped address is a loopback address or not, depending on the Python version: it is refused
    return address.is_loopback if isinstance(address, IPv4Address) else address == IPv6Address("::1")


def _leaves_base(path: str) -> bool:
    """Whether some server could read a dot segment in ``path``: encoded more than once, with parameters (``..;v=1``)
    or between backslashes."""
    for _ in range(_MAX_ENCODINGS):
        decoded = unquote(path)
        if decoded == path:
            return any(part.partition(";")[0] in (".", "..") for part in _SEPARATOR.split(path))
        path = decoded
    return True


_LEFT: ContextVar[Callable[[], float]] = ContextVar("sharpit_request_time_left")


@contextmanager
def time_limit(seconds: float) -> Generator[None]:
    """One limit for all that a timed connection does in this block, the hops of a redirect included."""
    end = time.monotonic() + seconds

    def left() -> float:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    token = _LEFT.set(left)
    try:
        yield
    finally:
        _LEFT.reset(token)


class _SendingBroke(OSError):
    """The connection was made and broke while a request was being sent: the server may hold a part of it."""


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
        self._stream.close()  # an error's traceback may keep this object, and with it the socket
        super().close()


class _TimedConnection(http.client.HTTPConnection):
    """A connection whose every step has what is left of the ``time_limit`` it was made in.

    Not bounded: the host name lookup, and trying the addresses of one name after another, each with the time that was
    left when connecting began.
    """

    def __init__(self, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self._left = left = _LEFT.get()
        self._sent = False
        response_class: Any = self.response_class

        def respond(sock: Any, *args: Any, **options: Any) -> http.client.HTTPResponse:
            return response_class(_TimedStream(sock, left), *args, **options)

        cast("Any", self).response_class = respond

    def connect(self) -> None:
        self.timeout = self._left()
        super().connect()
        self.sock.settimeout(self._left())  # for the TLS handshake, which follows

    def send(self, data: Any) -> None:
        if self.sock is None:
            self.connect()
        try:
            cast("Any", self.sock).settimeout(self._left())  # for all of ``data``: ``sendall`` does not start it again
            self._sent = True
            super().send(data)
        except OSError as error:
            if self._sent:
                raise _SendingBroke(error) from None
            raise


# in this order ``HTTPSConnection.connect`` runs ``_TimedConnection.connect`` before its handshake
class _TimedTlsConnection(http.client.HTTPSConnection, _TimedConnection):
    pass


class _LoopbackConnection(_TimedConnection):
    """Refuses a server that is not on this machine before a byte is sent: ``localhost`` is only a name."""

    def connect(self) -> None:
        super().connect()
        if not _is_loopback(self.sock.getpeername()[0]):
            raise _Refused("cleartext")


class _TimedHandler(urllib.request.HTTPHandler):
    connection_class: type[_TimedConnection] = _TimedConnection

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self.connection_class, req)


class _LoopbackHandler(_TimedHandler):
    connection_class = _LoopbackConnection


class _TimedTlsHandler(urllib.request.HTTPSHandler):
    def do_open(self, http_class: Any, req: urllib.request.Request, **options: Any) -> http.client.HTTPResponse:
        return super().do_open(cast("Any", _TimedTlsConnection), req, **options)


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        fp.close()  # urllib would read the whole body, whatever its size, and drop it
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def timed_opener() -> urllib.request.OpenerDirector:
    """urllib's default opener (proxies, redirects, the host's TLS defaults) for use inside ``time_limit``."""
    return urllib.request.build_opener(_TimedHandler, _TimedTlsHandler, _RedirectHandler)


class ProviderTransport:
    """Sends ``headers`` to ``base_uri`` and nowhere else; built for one scan and its deadline."""

    def __init__(
        self,
        base_uri: str,
        headers: Mapping[str, str],
        deadline: ScanDeadline,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        secrets: Iterable[str] = (),
        accept: str = "application/json",
    ) -> None:
        """``secrets``: what an answer must not show either, when ``headers`` hold it in another form (Basic)."""
        base = parse_credentialed_base_uri(base_uri)
        if base is None:
            raise ValueError(CREDENTIALED_BASE_URI_RULE)
        if not all(map(is_header_value, headers.values())):
            raise ValueError("A credential contains a character that an HTTP header cannot carry.")
        credentials = dict(headers)

        # a closure, not an attribute: ``vars()``, a debugger's object view and ``pickle`` do not reach the values
        def request(method: str, target: str, data: bytes | None) -> urllib.request.Request:
            content = {} if data is None else {"Content-Type": "application/json"}
            sent = {"Accept": accept, **content, **credentials}
            return urllib.request.Request(base + target, data=data, headers=sent, method=method)  # noqa: S310

        self._request = request
        self._clean = cleaner((*credentials.values(), *secrets))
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

    def get_page(
        self, path: str, query: Mapping[str, str | int] | None, max_bytes: int, what: str
    ) -> tuple[list[Any], int | None]:
        """The JSON list at ``path`` and its ``X-Total-Count``, or None when that header holds no count."""
        target = path + ("?" + urlencode(query, quote_via=quote) if query else "")
        return self._json("GET", path, target, None, max_bytes, what, list, _with_total_count)

    def send_json(
        self,
        method: str,
        path: str,
        body: object,
        max_bytes: int,
        what: str,
        *,
        query: Mapping[str, str | int] | None = None,
        expect: type[dict[str, Any]] | type[list[Any]] = dict,
    ) -> Any:
        target = path + ("?" + urlencode(query, quote_via=quote) if query else "")
        return self._json(method, path, target, json.dumps(body).encode("utf-8"), max_bytes, what, expect)

    def _json(
        self,
        method: str,
        path: str,
        target: str,
        data: bytes | None,
        max_bytes: int,
        what: str,
        expect: type,
        read: Callable[[http.client.HTTPResponse, Any], Any] = lambda _response, value: value,
    ) -> Any:
        try:
            if not path.startswith("/") or path.startswith("//") or _NOT_A_PATH.search(path) or _leaves_base(path):
                raise _Refused("address")
            return self._exchange(self._request(method, target, data), max_bytes, expect, read)
        except _Refused as refusal:
            kind, status, connected = refusal.kind, refusal.status, refusal.connected
        text = _TEXTS[kind].format(what=what, status=status, limit=max_bytes)
        if not connected and any(map(os.environ.get, _PROXY_VARIABLES)):
            text += " A proxy variable is set, and sharpit does not use a proxy for requests with a credential."
        # raised outside the handler: a chained exception would carry the request, the address and the answer
        raise ProviderHttpError(status, kind, text)

    def _exchange(
        self,
        request: urllib.request.Request,
        max_bytes: int,
        expect: type,
        read: Callable[[http.client.HTTPResponse, Any], Any],
    ) -> Any:
        """One request (BootUI ``sendBounded``). The budget bounds connecting, the TLS handshake, sending and the
        whole answer together.

        Two things stay outside it, because this package never imports ``socket``: the host name lookup has no limit,
        and when a name has several addresses, each is tried in turn with the time that was left when connecting began.
        """
        try:
            budget = self._deadline.request_budget(self._timeout)
        except TimeoutError:
            raise _Refused("deadline") from None
        try:
            with internal(), time_limit(budget.timeout):
                # a bare director: ``build_opener`` would add the redirect handler and the environment's proxies
                opener = urllib.request.OpenerDirector()
                # debug level 0: ``http.client`` would print the credential when the host has set its level
                opener.add_handler(
                    _TimedTlsHandler(debuglevel=0, context=self._verifying_context())
                    if self._secure
                    else _LoopbackHandler(debuglevel=0)
                )
                with opener.open(request, timeout=budget.timeout) as response:
                    return read(response, _read_json(response, max_bytes, expect, self._clean))
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise self._refusal(error, budget) from None

    def _verifying_context(self) -> Any:
        """The transport's own context: a host may have switched off the checks of ``urllib``'s default one."""
        if self._context is None:
            try:
                context = ssl.create_default_context()
            except Exception:  # SSLKEYLOGFILE names a file that cannot be written, or the host replaced the factory
                raise _Refused("tls") from None
            if not context.check_hostname:  # the host replaced the factory itself
                raise _Refused("tls")
            self._context = context
        return self._context

    def _refusal(self, error: Exception, budget: RequestBudget) -> _Refused:
        connected = not isinstance(error, urllib.error.URLError)  # urllib wraps the failures up to the sent request
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        if isinstance(reason, _SendingBroke):
            connected, reason = True, reason.args[0]
        timed_out = isinstance(reason, TimeoutError)
        if self._deadline.check_expired() or (timed_out and budget.capped_by_deadline):
            self._deadline.mark_expired()
            return _Refused("deadline", connected=connected)
        if connected:
            return _Refused("timeout" if timed_out else "transport")
        if type(reason).__module__ in ("ssl", "_ssl"):
            return _Refused("tls")
        return _Refused("connect", connected=False)


def _with_total_count(response: http.client.HTTPResponse, items: list[Any]) -> tuple[list[Any], int | None]:
    text = (response.headers.get("X-Total-Count") or "").strip()
    return items, int(text) if _COUNT.fullmatch(text) else None


def cleaner(credentials: Iterable[str]) -> Callable[[Any], Any]:
    """Replaces the credentials, also percent-encoded, and lone surrogates in every string and key of a JSON value."""
    secrets = {secret for value in credentials if (secret := _AUTH_SCHEME.sub("", value).strip())}
    forms = {form for secret in secrets for form in (secret, quote(secret), quote(secret, safe=""))}
    longest_first = sorted(forms, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, longest_first)) or "(?!)", re.IGNORECASE)

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return pattern.sub(_HIDDEN, _SURROGATE.sub("\ufffd", value))
        if isinstance(value, list):
            return [clean(item) for item in cast("list[Any]", value)]
        if isinstance(value, dict):
            return {clean(key): clean(item) for key, item in cast("dict[str, Any]", value).items()}
        return value

    return clean


def _read_part(response: http.client.HTTPResponse, size: int) -> bytes:
    try:
        return response.read1(size)
    finally:
        # Before Python 3.14, http.client accepts the chunk size "-1" and reads without end; 3.14 breaks the connection
        if response.chunked and (response.chunk_left or 0) < 0:
            raise _Refused("transport")


def _read_json(response: http.client.HTTPResponse, max_bytes: int, expect: type, clean: Callable[[Any], Any]) -> Any:
    status = response.status
    if status in _REDIRECTS:
        raise _Refused("redirect", status)
    if not 200 <= status < 300:
        raise _Refused("status", status)
    body = bytearray()
    while part := _read_part(response, min(_READ_SIZE, max_bytes + 1 - len(body))):
        body += part
        if len(body) > max_bytes:
            raise _Refused("too-large")
    try:
        value = clean(json.loads(body.decode("utf-8")))
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, expect):
        raise _Refused("malformed")
    return value
