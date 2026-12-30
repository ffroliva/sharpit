"""Bounded, in-process HTTP probes (spec §7.11)."""

from __future__ import annotations

import asyncio
import posixpath
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import quote, unquote, urlsplit

from sharpit.engine.capture import under
from sharpit.engine.masking import Masker
from sharpit.engine.paging import BadRequest
from sharpit.engine.sqla.dialect_source import exception_dialect
from sharpit.engine.sqltext import Dialect, error_text, is_database_exception

MAX_METHOD_BYTES = 32
MAX_PATH_BYTES = 2048
MAX_REQUEST_BODY_BYTES = 64 * 1024
MAX_HEADER_COUNT = 50
MAX_HEADER_NAME_BYTES = 256
MAX_HEADER_VALUE_BYTES = 8 * 1024
MAX_TOTAL_HEADER_BYTES = 32 * 1024
MAX_RESPONSE_BODY_BYTES = 1 << 20
PROBE_TIMEOUT = 10.0
RESTRICTED_HEADERS = frozenset(
    {
        "host",
        "connection",
        "content-length",
        "expect",
        "upgrade",
        "transfer-encoding",
        "proxy-connection",
        "keep-alive",
        "te",
        "x-sharpit-probe",
    }
)
ALLOWED_RESPONSE_HEADERS = frozenset({"content-type", "content-length", "location", "x-sharpit-request-id"})
_HEADER_TOKEN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$", re.ASCII)
_METHODS = "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS"


@dataclass(frozen=True)
class ProbeRequest:
    method: str
    path: str
    body: str
    headers: dict[str, str]


def _utf8_size(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise BadRequest("HTTP Probe request contains invalid Unicode") from exc


def _normal_path(path: str) -> str:
    decoded = unquote(path)
    leading = decoded.startswith("/")
    normalized = posixpath.normpath(decoded)
    return ("/" + normalized.lstrip("/")) if leading else normalized


def _validated_method(body: dict[str, Any]) -> str:
    method = body.get("method")
    if method is None or not str(method).strip():
        method = "GET"
    if not isinstance(method, str):
        raise BadRequest("HTTP Probe request method is invalid")
    if _utf8_size(method) > MAX_METHOD_BYTES:
        raise BadRequest(f"HTTP Probe request method exceeds the maximum of {MAX_METHOD_BYTES} bytes")
    method = method.strip().upper()
    if method not in _METHODS.split(", "):
        raise BadRequest(f"HTTP Probe request method must be one of {_METHODS}")
    return method


def _validated_path(body: dict[str, Any], settings_path: str, host_root_path: str) -> str:
    path = body.get("path")
    if path is None or not str(path).strip():
        path = "/"
    if not isinstance(path, str):
        raise BadRequest("HTTP Probe request path is invalid")
    if _utf8_size(path) > MAX_PATH_BYTES:
        raise BadRequest(f"HTTP Probe request path exceeds the maximum of {MAX_PATH_BYTES} bytes")
    parsed = urlsplit(path)
    if not path.startswith("/"):
        raise BadRequest("HTTP Probe request path must start with '/'")
    if parsed.scheme or parsed.netloc or path.startswith("//"):
        raise BadRequest("HTTP Probe request path must not include a host")
    decoded_path = unquote(parsed.path)
    segments = decoded_path.split("/")
    if ".." in segments:
        raise BadRequest("HTTP Probe request path must not contain '..' segments")
    normalized = _normal_path(parsed.path)
    host_mount = host_root_path.rstrip("/") + settings_path
    if under(normalized, settings_path) or under(normalized, host_mount):
        raise BadRequest("HTTP Probe cannot target sharpit itself")
    return path


def _validated_payload(body: dict[str, Any]) -> str:
    payload = body.get("body")
    if payload is None:
        payload = ""
    if not isinstance(payload, str):
        raise BadRequest("HTTP Probe request body must be a string")
    if _utf8_size(payload) > MAX_REQUEST_BODY_BYTES:
        raise BadRequest(f"HTTP Probe request body exceeds the maximum of {MAX_REQUEST_BODY_BYTES} bytes")
    return payload


def _validated_header(name: object, value: object, total: int) -> tuple[str, str, int] | None:
    """``(lowercase name, value, new running total)``, or ``None`` for a null value."""
    if not isinstance(name, str) or _utf8_size(name) > MAX_HEADER_NAME_BYTES:
        raise BadRequest(f"HTTP Probe request header name exceeds the maximum of {MAX_HEADER_NAME_BYTES} bytes")
    if not _HEADER_TOKEN.fullmatch(name):
        raise BadRequest("HTTP Probe request header name is invalid")
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadRequest("HTTP Probe request header value is invalid")
    value_size = _utf8_size(value)
    if value_size > MAX_HEADER_VALUE_BYTES:
        raise BadRequest(f"HTTP Probe request header value exceeds the maximum of {MAX_HEADER_VALUE_BYTES} bytes")
    if any(char in value for char in "\r\n\x00"):
        raise BadRequest("HTTP Probe request header value contains a forbidden character")
    total += _utf8_size(name) + value_size
    if total > MAX_TOTAL_HEADER_BYTES:
        raise BadRequest(f"HTTP Probe request headers exceed the maximum total of {MAX_TOTAL_HEADER_BYTES} bytes")
    return name.lower(), value, total


def _validated_headers(body: dict[str, Any]) -> dict[str, str]:
    raw_headers = body.get("headers")
    if raw_headers is None:
        raw_headers = {}
    if not isinstance(raw_headers, dict):
        raise BadRequest("HTTP Probe request headers must be an object")
    raw_headers = cast("dict[object, object]", raw_headers)
    if len(raw_headers) > MAX_HEADER_COUNT:
        raise BadRequest(f"HTTP Probe request exceeds the maximum of {MAX_HEADER_COUNT} request headers")
    headers: dict[str, str] = {}
    total = 0
    for name, value in raw_headers.items():
        checked = _validated_header(name, value, total)
        if checked is None:
            continue
        lowered, value, total = checked
        if lowered not in RESTRICTED_HEADERS:
            headers[lowered] = value
    return headers


def validate_probe(body: dict[str, Any], settings_path: str, host_root_path: str = "") -> ProbeRequest:
    method = _validated_method(body)
    path = _validated_path(body, settings_path, host_root_path)
    payload = _validated_payload(body)
    return ProbeRequest(method, path, payload, _validated_headers(body))


class ProbeSlots:
    """Thread-safe cap shared by probes handled on different event loops."""

    def __init__(self, limit: int = 4) -> None:
        self.limit = limit
        self._count = 0
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def acquire(self) -> bool:
        with self._lock:
            if self._count >= self.limit:
                return False
            self._count += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._count = max(0, self._count - 1)


def _status_text(status: int) -> str:
    return {
        200: "OK",
        201: "Created",
        204: "No Content",
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        500: "Internal Server Error",
    }.get(status, f"HTTP {status}")


def _headers(headers: list[tuple[bytes, bytes]], masker: Masker) -> dict[str, str]:
    grouped: dict[str, list[str]] = {}
    for key, value in headers:
        name = key.decode("latin-1").lower()
        if name in ALLOWED_RESPONSE_HEADERS:
            grouped.setdefault(name, []).append(value.decode("latin-1"))
    result = {name: ", ".join(values) for name, values in grouped.items()}
    if "location" in result:
        masked = (masker.mask_text(result["location"]) or "").encode("utf-8")[:MAX_HEADER_VALUE_BYTES]
        result["location"] = masked.decode("utf-8", errors="ignore")
    return result


def _body(raw: bytes, content_type: str | None, masker: Masker) -> str | None:
    if not raw:
        return ""
    if content_type is not None:
        media_type = content_type.partition(";")[0].strip().lower()
        textual = media_type.startswith("text/") or any(
            marker in media_type for marker in ("json", "xml", "javascript", "x-www-form-urlencoded")
        )
        if not textual:
            return f"<{len(raw)} bytes, {content_type}>"
    text = raw.decode("utf-8", errors="replace")
    return masker.mask_text(text)


def _task_done(task: asyncio.Task[Any], on_complete: Callable[[], None]) -> None:
    """Retrieve a late exception before releasing the slot so asyncio cannot log unmasked app data."""
    if not task.cancelled():
        task.exception()
    on_complete()


_PENDING_TASKS: set[asyncio.Task[Any]] = set()
_CANCELLATION_TURNS = 20  # of the event loop, for host code that ends at its cancellation without a further wait


def _hold(task: asyncio.Task[Any], on_complete: Callable[[], None]) -> None:
    """Reference a host task until it ends (the loop does not), then retrieve its exception."""
    _PENDING_TASKS.add(task)

    def finish(completed: asyncio.Task[Any]) -> None:
        _PENDING_TASKS.discard(completed)
        _task_done(completed, on_complete)

    task.add_done_callback(finish)


async def await_host[T](
    call: Awaitable[T], budget: asyncio.Timeout, on_complete: Callable[[], None] = lambda: None
) -> T:
    """``await call`` inside ``budget``, but a cancellation does not wait for host code that catches it and waits on.

    anyio 4.17.0 does that while a worker thread runs. What ends within a few turns of the loop after ``budget``
    expired still counts; anything else runs on detached. ``on_complete`` runs when the call has really ended.
    """

    async def run() -> T:
        return await call

    caller = cast("asyncio.Task[Any]", asyncio.current_task())
    requests = caller.cancelling()
    # a coroutine is the task itself: cancelled before its first step inside run(), it would never be awaited
    task = asyncio.create_task(call if asyncio.iscoroutine(call) else run())
    _hold(task, on_complete)
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.cancel()
        # the caller itself was cancelled, perhaps in the same turn as the one request of budget
        if not budget.expired() or caller.cancelling() - requests > 1:
            raise
        for _ in range(_CANCELLATION_TURNS):
            if task.done():
                break
            await asyncio.sleep(0)
        if not task.done():
            raise
    return task.result()


def _probe_scope(request: ProbeRequest, caller_scope: Mapping[str, Any], host_root_path: str) -> dict[str, Any]:
    parsed = urlsplit(request.path)
    path_prefix = host_root_path.rstrip("/")
    raw_path = quote(path_prefix + parsed.path, safe="/%:@!$&'()*+,;=-._~").encode("ascii")
    incoming = [
        (name.encode("latin-1"), value.encode("latin-1", errors="replace")) for name, value in request.headers.items()
    ]
    for name, value in caller_scope.get("headers", ()):
        if name.lower() == b"host":
            incoming.append((b"host", value))
            break
    incoming.append((b"x-sharpit-probe", b"1"))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": request.method,
        "scheme": "http",
        "path": path_prefix + unquote(parsed.path),
        "raw_path": raw_path,
        "query_string": quote(parsed.query, safe="%=&;/:@!$'()*+,-._~?").encode("ascii"),
        "root_path": host_root_path,
        "headers": incoming,
        "client": caller_scope.get("client"),
        "server": caller_scope.get("server"),
        "state": dict(caller_scope.get("state", {})),
        "extensions": {"sharpit.probe": True},
    }


def _probe_result(
    status: int,
    headers: dict[str, str],
    body: str | None,
    started: float,
    error: str | None,
    truncated: bool,
) -> dict[str, Any]:
    return {
        "status": status,
        "statusText": _status_text(status) if status else "Error",
        "headers": headers,
        "body": body,
        "durationMs": round((time.monotonic() - started) * 1000),
        "error": error,
        "truncated": truncated,
    }


def _exception_message(masker: Masker, exc: Exception, application: Callable[[], Dialect | None]) -> str:
    dialect = exception_dialect(exc, application)
    if is_database_exception(exc):
        return error_text(masker, exc, dialect) or type(exc).__name__
    # as a7a6ff2f: an unclassified error keeps its "Name: " diagnostics, masked
    return error_text(masker, f"{type(exc).__name__}: {exc}", dialect) or type(exc).__name__


def _cancel_host(cancel_host: list[Callable[[], None]], task: asyncio.Task[Any]) -> None:
    if cancel_host:
        cancel_host[0]()
    else:
        task.cancel()


def _detach_timed_out(
    task: asyncio.Task[Any], cancel_host: list[Callable[[], None]], on_complete: Callable[[], None] | None
) -> bool:
    """Cancel a timed-out host task and keep it referenced until it ends; True when it now owns the slot release."""
    _cancel_host(cancel_host, task)
    _hold(task, on_complete or (lambda: None))
    return on_complete is not None


class RequestChannel:
    """The ASGI ``receive``/``send`` of an in-process request.

    ``receive`` gives the request once, then a disconnect when ``finished`` is set, which ``send`` does when the
    response has ended. A subclass records the response in ``_record``.
    """

    def __init__(self, request_body: bytes = b"") -> None:
        self.request_body = request_body
        self.finished = asyncio.Event()
        self._first_receive = True
        self._trailers_announced = False

    async def send(self, message: MutableMapping[str, Any]) -> None:
        self._record(message)
        if message["type"] == "http.response.start":
            self._trailers_announced = message.get("trailers", False)
        elif message["type"] == "http.response.body":
            if message.get("more_body", False):
                # a handler that streams without a pause must give up the loop, or the time limit cannot fire; no
                # other message yields, so an answer that is already late is still read whole
                await asyncio.sleep(0)
            elif not self._trailers_announced:
                self.finished.set()
        elif message["type"] == "http.response.trailers":
            self.finished.set()

    def _record(self, message: MutableMapping[str, Any]) -> None:
        raise NotImplementedError

    async def receive(self) -> dict[str, Any]:
        if self._first_receive:
            self._first_receive = False
            return {"type": "http.request", "body": self.request_body, "more_body": False}
        await self.finished.wait()
        return {"type": "http.disconnect"}


class _Channel(RequestChannel):
    """The probe's channel: one request body, then a response capped at ``max_body`` bytes."""

    def __init__(self, request_body: bytes, max_body: int) -> None:
        super().__init__(request_body)
        self.max_body = max_body
        self.sent_body = bytearray()
        self.headers: list[tuple[bytes, bytes]] = []
        self.status = 0
        self.truncated = False

    def _record(self, message: MutableMapping[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = list(message.get("headers", []))
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            room = max(0, self.max_body - len(self.sent_body))
            self.sent_body.extend(chunk[:room])
            if len(chunk) > room:
                self.truncated = True
                raise asyncio.CancelledError


async def _invoke_host(
    host_app: Any,
    host_runner: Callable[..., Awaitable[None]] | None,
    scope: dict[str, Any],
    channel: _Channel,
    cancel_host: list[Callable[[], None]],
) -> None:
    if host_runner is None:
        await host_app(scope, channel.receive, channel.send)
    else:
        await host_runner(host_app, scope, channel.receive, channel.send, cancel_host.append)


async def run_probe(
    host_app: Any,
    request: ProbeRequest,
    caller_scope: Mapping[str, Any],
    host_root_path: str,
    masker: Masker,
    *,
    application: Callable[[], Dialect | None],
    timeout: float = PROBE_TIMEOUT,  # NOSONAR - asyncio.timeout() would cancel the task
    max_body: int = MAX_RESPONSE_BODY_BYTES,
    on_complete: Callable[[], None] | None = None,
    host_runner: Callable[..., Awaitable[None]] | None = None,
) -> dict[str, Any]:
    request_body = request.body.encode("utf-8") if request.method in {"POST", "PUT", "PATCH"} else b""
    scope = _probe_scope(request, caller_scope, host_root_path)
    channel = _Channel(request_body, max_body)
    finished = channel.finished
    started = time.monotonic()
    cancel_host: list[Callable[[], None]] = []
    task = asyncio.create_task(_invoke_host(host_app, host_runner, scope, channel, cancel_host))
    transferred_slot = False
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            finished.set()
            transferred_slot = _detach_timed_out(task, cancel_host, on_complete)
            return _probe_result(
                channel.status, {}, _body(bytes(channel.sent_body), None, masker), started,
                f"HTTP Probe timed out after {timeout:g}s", False,
            )  # fmt: skip
        await task
    except asyncio.CancelledError:
        if not channel.truncated:
            _cancel_host(cancel_host, task)
            if on_complete is not None and not transferred_slot:
                task.add_done_callback(lambda completed: _task_done(completed, on_complete))
                transferred_slot = True
            raise
    except Exception as exc:  # noqa: BLE001 - app exceptions become a stable masked probe response
        message = _exception_message(masker, exc, application)
        return _probe_result(500, {}, _body(bytes(channel.sent_body), None, masker), started, message, False)
    finally:
        finished.set()
        if on_complete is not None and not transferred_slot:
            on_complete()
    headers = _headers(channel.headers, masker)
    body = _body(bytes(channel.sent_body), headers.get("content-type"), masker)
    error = "HTTP Probe target returned no response" if channel.status == 0 else None
    return _probe_result(channel.status, headers, body, started, error, channel.truncated)
