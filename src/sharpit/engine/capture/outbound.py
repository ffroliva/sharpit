"""Outgoing HTTP calls (BootUI ``RestClientTraceRecorder``) as the journal's ``rest-client`` events: the only module
that wraps httpx, requests, urllib3, ``urllib.request`` and aiohttp.

None of them is imported here. A client is wrapped when the host has already loaded it, or the moment the host loads
it (``_LateImport``, scoped to their names). The wrap is process-wide and holds every armed recorder (one per
``install()``) by a weak reference; the last one out restores the originals. A wrapper that cannot be taken off, because
another tool wrapped it since, passes every call through.

One call is one event, whatever it goes through: the outermost client records it (requests goes through urllib3 and
``http.client``), with its redirects and its authentication. The wrapped methods are the ones that hold the whole call
and not the reading of a streamed body; ``Client.send`` and aiohttp's ``connect`` stay the host's own functions, because
the outbound-URL sensor (``engine/sensors/sinks/clients.py``) finds them by their code.

The end of a call is the head of its response. requests and urllib3 read the body before they return, so the moment
``http.client`` had the head is kept (``_note_head``). Reading a body is therefore never counted: ``LIMITATION``.

An event holds the method, the scheme, the host, the shape of the path (``outbound_target``), the status and the type of
an exception: no query, credential, header, body or exception text, and no call site (BootUI's frames).

The host's call is never changed: it gets its own response object, no body is read, a coroutine function stays one, and
an error in here loses the event (counted as dropped), never the call.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.abc
import logging
import re
import sys
import threading
import time
import weakref
from asyncio import _get_running_loop  # pyright: ignore[reportPrivateUsage] - as sources/dispatch.py
from collections.abc import Callable
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any, NamedTuple

from sharpit.engine import otel
from sharpit.engine.capture import wraps
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo, children_wanted
from sharpit.engine.capture.journal_events import ON_EVENT_LOOP
from sharpit.engine.capture.outbound_target import is_other_protocol, method_of, target_of
from sharpit.engine.capture.traces import span_buffer

if TYPE_CHECKING:
    from types import FrameType

    from sharpit.engine.context import SharpitContext

SOURCE = "rest-client"
HOOK = "outbound-http"
TAG = "outbound-http"
SLOW_CALL_NANOS = 1_000 * 1_000_000  # bootui.rest-client-trace.slow-call-threshold-millis
LIMITATION = (
    "Outbound HTTP calls are recorded for httpx, requests, urllib3, `urllib.request` and aiohttp, up to the head of "
    "the response: reading the body is not counted, and a call of another client is not recorded."
)
logger = logging.getLogger("sharpit")
_PATCHED = "__sharpit_outbound_import__"
# httpx transports that call an application in this process: no call leaves it (Starlette's TestClient is an httpx
# client)
_IN_PROCESS = frozenset({"starlette.testclient", "httpx._transports.asgi", "httpx._transports.wsgi"})

_WHOLE_ADDRESS = re.compile(r"[a-zA-Z][a-zA-Z0-9+-]*:|/")  # urllib3's ``_SCHEME_RE``: any other text starts with a host
_WITH_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+-]*://")

Args = tuple[Any, ...]
Kwargs = dict[str, Any]


def _argument(args: Args, kwargs: Kwargs, index: int, name: str) -> Any:
    return args[index] if len(args) > index else kwargs[name]


def _of_request(args: Args, kwargs: Kwargs) -> tuple[object, str]:
    request = _argument(args, kwargs, 1, "request")
    return request.method, str(request.url)


def _of_pool_manager(args: Args, kwargs: Kwargs) -> tuple[object, str]:
    url = str(_argument(args, kwargs, 2, "url"))
    if not _WHOLE_ADDRESS.match(url):
        url = f"//{url}"
    return _argument(args, kwargs, 1, "method"), f"http:{url}" if url.startswith("//") else url


def _of_pool(args: Args, kwargs: Kwargs) -> tuple[object, str]:
    pool, url = args[0], str(_argument(args, kwargs, 2, "url"))
    if _WITH_SCHEME.match(url):  # through a proxy the whole address
        return _of_pool_manager(args, kwargs)
    path = url if url.startswith("/") else f"/{url}"  # any other text is sent to the pool's host: never a host itself
    host = f"[{pool.host}]" if ":" in pool.host else pool.host
    port = "" if pool.port in (None, {"http": 80, "https": 443}.get(pool.scheme)) else f":{pool.port}"
    return _argument(args, kwargs, 1, "method"), f"{pool.scheme}://{host}{port}{path}"


def _of_opener(args: Args, kwargs: Kwargs) -> tuple[object, str]:
    url = _argument(args, kwargs, 1, "fullurl")
    if not isinstance(url, str):
        return url.get_method(), url.full_url
    data = args[2] if len(args) > 2 else kwargs.get("data")
    return "GET" if data is None else "POST", url


def _of_session(args: Args, kwargs: Kwargs) -> tuple[object, str, str]:
    url, base = str(_argument(args, kwargs, 2, "str_or_url")), getattr(args[0], "_base_url", None)
    return _argument(args, kwargs, 1, "method"), url, "" if base is None else str(base)


def _leaves_process(args: Args, kwargs: Kwargs) -> bool:
    client, request = args[0], _argument(args, kwargs, 1, "request")
    return type(client._transport_for_url(request.url)).__module__ not in _IN_PROCESS


def _always(args: Args, kwargs: Kwargs) -> bool:
    del args, kwargs
    return True


class _Client(NamedTuple):
    """One wrapped method: ``module.owner.method``."""

    label: str  # ``clientType``
    module: str
    owner: str
    method: str
    # the method and the address, as the client got them, and the base the address is relative to
    describe: Callable[[Args, Kwargs], tuple[object, str] | tuple[object, str, str]]
    is_async: bool = False
    leaves: Callable[[Args, Kwargs], bool] = _always
    goes_through: frozenset[str] = frozenset()  # the clients that are this call, not another one

    @property
    def key(self) -> str:
        return f"{self.module}.{self.owner}.{self.method}"


_URLLIB3 = frozenset({"urllib3"})
_HTTPX = frozenset({"httpx.Client", "httpx.AsyncClient"})
_CLIENTS = (
    _Client("httpx.Client", "httpx", "Client", "_send_handling_auth", _of_request, leaves=_leaves_process),
    _Client("httpx.AsyncClient", "httpx", "AsyncClient", "_send_handling_auth", _of_request, True, _leaves_process),
    _Client("requests", "requests", "Session", "send", _of_request, goes_through=_URLLIB3),
    _Client("urllib3", "urllib3", "PoolManager", "urlopen", _of_pool_manager, goes_through=_URLLIB3),
    _Client("urllib3", "urllib3", "HTTPConnectionPool", "urlopen", _of_pool, goes_through=_URLLIB3),
    _Client("urllib.request", "urllib.request", "OpenerDirector", "open", _of_opener),
    _Client("aiohttp", "aiohttp", "ClientSession", "_request", _of_session, True),
)
_POOL = "urllib3.HTTPConnectionPool.urlopen"  # requests and a pool manager go through it
_HEAD = ("http.client", "HTTPConnection", "getresponse")
_WATCHED = frozenset({"httpx", "requests", "urllib3", "aiohttp"})  # ``urllib.request`` is loaded with sharpit


def _request_of(client: _Client, args: Args, kwargs: Kwargs) -> object:
    if client.describe is not _of_request:
        return None
    return args[1] if len(args) > 1 else kwargs.get("request")


def _in_requests_redirect(owner: object) -> bool:
    """Whether a nested ``requests.Session.send`` was called directly by ``resolve_redirects``."""
    frame: FrameType | None = sys._getframe(1)  # pyright: ignore[reportPrivateUsage]
    while frame is not None:
        if frame.f_locals.get("self") is owner:
            return frame.f_code.co_name == "resolve_redirects"
        frame = frame.f_back
    return False


class _Call:
    """A call in flight, for the clients it goes through."""

    __slots__ = ("client", "ended", "epoch_ms", "head_ns", "owner", "request", "started_ns", "token")

    def __init__(self, client: _Client, owner: object, request: object = None) -> None:
        self.client = client
        self.owner = owner
        self.request = request
        self.head_ns: int | None = None
        self.ended = False  # a task that outlives the call holds a copy of its context
        self.token: Token[_Call | None] | None = None
        self.epoch_ms = time.time_ns() // 1_000_000
        self.started_ns = time.perf_counter_ns()

    def is_the_same(self, client: _Client, owner: object, request: object) -> bool:
        """Whether ``client``, called inside this call, is a part of it: a transport, a redirect or a second layer. A
        call of another client in there, or another request of the same httpx or requests client, such as one that
        fetches a token, is its own."""
        if client.label in self.client.goes_through:
            return True
        if client.label != self.client.label or owner is not self.owner:
            return False
        if client.label in _HTTPX:
            return request is not None and request is self.request
        if client.label == "requests":
            return (request is not None and request is self.request) or _in_requests_redirect(owner)
        return True


_OPEN: ContextVar[_Call | None] = ContextVar("sharpit_outbound_call", default=None)


class _Outcome(NamedTuple):
    status: int | None
    failed: bool
    cancelled: bool
    error_type: str | None


def _status(holder: object, *names: str) -> int | None:
    values = (getattr(holder, name, None) for name in names)
    return next((int(v) for v in values if isinstance(v, int) and 100 <= v <= 599), None)


def _outcome(response: object, error: BaseException | None) -> _Outcome:
    """An HTTP error status is an answer (BootUI ``success``), also when the client raises it; an exception without one
    failed the call, and one that is no ``Exception`` stopped it."""
    if error is None:
        return _Outcome(_status(response, "status_code", "status"), False, False, None)
    name = type(error).__name__
    if not isinstance(error, Exception):
        return _Outcome(None, False, True, name)
    status = _status(error, "code", "status") or _status(getattr(error, "response", None), "status_code", "status")
    if status is not None and status >= 400:
        return _Outcome(status, False, False, None)
    return _Outcome(None, True, False, name)


def _on_event_loop(serving: Any, is_async: bool) -> bool | None:
    """Whether the call held the event loop that serves the application; ``None`` when not known. The rule of the
    ``sql`` event (``sources/dispatch.py``), apart from it: that one runs per statement, under a budget."""
    if serving is None:
        return None
    running = _get_running_loop()
    if running is None:
        return False if serving.is_running() else None
    if is_async:
        return False
    return True if running is serving else None


class OutboundRecorder:
    """The registry entry (``name``) of one installed context: it publishes, it keeps nothing."""

    name = HOOK

    def __init__(self, ctx: SharpitContext) -> None:
        self.context_id = ctx.context_id
        self.paused = False
        self.teardown_registered = False
        self.unseen: set[str] = set()  # the clients already reported as not observed
        self._ctx = ctx

    # --- the capture-hook registry entry (low-footprint) --------------------------------------------------------------

    def suspend(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    # --- recording ----------------------------------------------------------------------------------------------------

    def takes(self, info: RequestInfo | None, flagged: bool) -> bool:
        """Whether this application records the call. A call to a model is one event, the ``ai`` source's."""
        journal = self._ctx.capture.journal
        if self.paused or journal is None or not journal.accepts(SOURCE):
            return False
        span = otel.current_span()
        if span is not None and span_buffer(self._ctx).journals_call_of(span):
            return False
        return children_wanted(info, flagged)

    def publish(self, event: dict[str, str | int | bool | None], flagged: bool, is_async: bool) -> None:
        capture = self._ctx.capture
        if capture.journal is not None:
            event = {**event, ON_EVENT_LOOP: _on_event_loop(capture.loop, is_async)}
            capture.journal.offer_flat(event, flagged=flagged)

    def lost(self) -> None:
        """An event that could not be made, or a client that is not observed: what reads this source is incomplete."""
        journal = self._ctx.capture.journal
        if journal is not None:
            journal.count_dropped(SOURCE)

    # --- arming -------------------------------------------------------------------------------------------------------

    def attach(self) -> Callable[[], None] | None:
        """A ``CaptureState.attachers`` entry: wrap what is loaded and watch for the rest. ``None`` until every client
        is wrapped, so it runs again at startup and at the first request."""
        if self._arm():
            return self.disarm
        if not self.teardown_registered:
            self.teardown_registered = True
            self._ctx.capture.teardowns.append(self.disarm)
        return None

    def _arm(self) -> bool:
        # swapped whole under the lock, read without it by the wrappers
        global _refs  # noqa: PLW0603
        with _LOCK:
            _prune()
            _count_displaced()
            if not any(r is self for r in _live()):
                _refs = (*_refs, weakref.ref(self, _forget))
            if _FINDER not in sys.meta_path:  # before the wrap: an import from here on meets it
                sys.meta_path.insert(0, _FINDER)
            _wrap_loaded()
            return len(_WRAPPED) == len(_CLIENTS) + 1

    def disarm(self) -> None:
        self.teardown_registered = False
        with _LOCK:
            _prune(drop=self)


def observing(ctx: SharpitContext) -> bool:
    """Whether the calls of ``ctx``'s application are recorded: a read, it wraps nothing."""
    recorder = ctx.capture.outbound
    armed = any(r is recorder for r in _live()) and any(client.key in _WRAPPED for client in _CLIENTS)
    return armed and not _displaced()


# --- one call ---------------------------------------------------------------------------------------------------------


def _targets(info: RequestInfo | None) -> list[OutboundRecorder]:
    """In a request, its own application's recorder; outside one, every live recorder (the call is no application's)."""
    return [r for r in _live() if info is None or r.context_id == info.context_id]


def _begin(client: _Client, args: Args, kwargs: Kwargs) -> _Call | None:
    """The call that starts, or ``None`` when there is nothing to record: sharpit's own, or a part of another."""
    try:
        if INTERNAL.get():
            return None
        request = _request_of(client, args, kwargs)
        outer = _OPEN.get()
        if outer is not None and not outer.ended and outer.is_the_same(client, args[0], request):
            return None
        if not client.leaves(args, kwargs):
            return None
        call = _Call(client, args[0], request)
        call.token = _OPEN.set(call)
        return call
    except Exception:  # noqa: BLE001 - never an error into the host's call
        _lose()
        return None


def _end(call: _Call, args: Args, kwargs: Kwargs, response: object, error: BaseException | None) -> None:
    ended_ns = time.perf_counter_ns()
    call.ended = True
    # a copied context keeps the call, not the host's client or request
    token, call.token, call.owner, call.request = call.token, None, None, None
    try:
        if token is not None:
            _OPEN.reset(token)
        _record(call, args, kwargs, _outcome(response, error), ended_ns)
    except Exception:  # noqa: BLE001 - as above
        _lose()


def _lose() -> None:
    with contextlib.suppress(Exception):
        for recorder in _targets(REQUEST.get()):
            recorder.lost()


def _record(call: _Call, args: Args, kwargs: Kwargs, outcome: _Outcome, ended_ns: int) -> None:
    if outcome.status is not None and call.head_ns is not None:
        ended_ns = call.head_ns
    duration = max(ended_ns - call.started_ns, 0)
    flagged = outcome.failed or (outcome.status or 0) >= 400 or duration >= SLOW_CALL_NANOS
    info = REQUEST.get()
    takers = [r for r in _targets(info) if r.takes(info, flagged)]
    if not takers:
        return
    method, url, *base = call.client.describe(args, kwargs)
    target = target_of(url, *base)
    if target is None:
        if not is_other_protocol(url):
            for recorder in takers:
                recorder.lost()
        return
    event: dict[str, str | int | bool | None] = {
        "source": SOURCE,
        "epochMillis": call.epoch_ms,
        "durationNanos": duration,
        "completedNanos": ended_ns,
        "traceId": otel.current_trace_id(),
        "requestId": info.id if info is not None else None,
        "thread": threading.current_thread().name,
        "method": method_of(method),
        "scheme": target.scheme,
        "host": target.host,
        "path": target.path,
        "status": outcome.status,
        "clientType": call.client.label,
        "failed": outcome.failed,
        "cancelled": outcome.cancelled,
        "failedOrSlow": flagged,
        "errorType": outcome.error_type,
        "codePathStamp": 0,
    }
    for recorder in takers:
        recorder.publish(event, flagged, call.client.is_async)


def _sync(client: _Client, original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def call(*args: Any, **kwargs: Any) -> Any:
        started = _begin(client, args, kwargs) if _refs else None
        if started is None:
            return original(*args, **kwargs)
        try:
            response = original(*args, **kwargs)
        except BaseException as error:
            _end(started, args, kwargs, None, error)
            raise
        _end(started, args, kwargs, response, None)
        return response

    return call


def _async(client: _Client, original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def call(*args: Any, **kwargs: Any) -> Any:
        started = _begin(client, args, kwargs) if _refs else None
        if started is None:
            return await original(*args, **kwargs)
        try:
            response = await original(*args, **kwargs)
        except BaseException as error:
            _end(started, args, kwargs, None, error)
            raise
        _end(started, args, kwargs, response, None)
        return response

    return call


def _note_head(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def getresponse(*args: Any, **kwargs: Any) -> Any:
        response = original(*args, **kwargs)
        call = _OPEN.get()
        if call is not None:
            call.head_ns = time.perf_counter_ns()  # the last one: a redirect or a retry has its own
        return response

    return getresponse


# --- the process-wide wrap, shared by every armed recorder ------------------------------------------------------------

# A plain lock, not an RLock: ``_forget`` runs in a GC callback, possibly on the thread that is inside ``_arm``
_LOCK = threading.Lock()
_refs: tuple[weakref.ref[OutboundRecorder], ...] = ()
_WRAPPED: dict[str, tuple[type, Callable[[], bool]]] = {}  # the wrapped method -> its class and remover, in wrap order


def _live() -> list[OutboundRecorder]:
    return [r for ref in _refs if (r := ref()) is not None]


def _displaced() -> bool:
    """Whether another tool took the wrapper of a client off, for example with an original it had kept, so that calls
    pass unseen. Without its own wrapper a call that goes through urllib3 is still seen by the pool."""
    wrapped = [(client, entry[0]) for client in _CLIENTS if (entry := _WRAPPED.get(client.key)) is not None]
    seen = {client.key for client, owner in wrapped if wraps.holds(owner, client.method, TAG)}
    return any(c.key not in seen and not (c.goes_through and _POOL in seen) for c, _ in wrapped)


def _count_displaced() -> None:
    """Before a client is wrapped again: the calls it made in between are missing."""
    if _displaced():
        for recorder in _live():
            recorder.lost()


def _prune(*, dead: weakref.ref[OutboundRecorder] | None = None, drop: OutboundRecorder | None = None) -> None:
    """Under ``_LOCK``: forget the collected, ``dead`` and ``drop``; with no recorder left, restore the originals."""
    global _refs  # noqa: PLW0603
    _refs = tuple(ref for ref in _refs if ref is not dead and (r := ref()) is not None and r is not drop)
    if not _refs:
        for _, remove in reversed(_WRAPPED.values()):
            remove()
        _WRAPPED.clear()


def _forget(dead: weakref.ref[OutboundRecorder]) -> None:
    """An application was collected without shutting down. Never blocks: a busy registry is pruned by its next change,
    and the wrappers already skip a dead reference."""
    if _LOCK.acquire(blocking=False):
        try:
            _prune(dead=dead)
        finally:
            _LOCK.release()


def _wrap(key: str, cls: object, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> bool:
    """Wrap ``cls.name`` where it is defined; ``False`` when it cannot be, so its calls are not observed."""
    owner = next((c for c in getattr(cls, "__mro__", ()) if name in c.__dict__), None)
    if owner is None:
        return False
    if key in _WRAPPED and _WRAPPED[key][0] is owner and wraps.holds(owner, name, TAG):
        return True
    remove = wraps.wrap(owner, name, make, tag=TAG)
    if remove is None:
        if not wraps.holds(owner, name, TAG):
            return False
        remove = _stays  # ours, from an earlier arm: another tool wrapped it since, so it could not be taken off
    if key in _WRAPPED:
        _WRAPPED[key][1]()  # the class of a module that was loaded again; does nothing to a wrapper that was taken off
    _WRAPPED[key] = (owner, remove)
    return True


def _stays() -> bool:
    return False


def _wrap_loaded(just_loaded: str | None = None) -> None:
    """Under ``_LOCK``: wrap every client that is loaded, and say which cannot be. A module still marked as loading is
    left to ``_LateImport``, which names it ``just_loaded``."""
    module, owner, name = _HEAD
    _wrap(".".join(_HEAD), getattr(sys.modules.get(module), owner, None), name, _note_head)
    for client in _CLIENTS:
        loaded = sys.modules.get(client.module)
        if loaded is None or (client.module != just_loaded and _is_loading(loaded)):
            continue
        make = functools.partial(_async if client.is_async else _sync, client)
        if not _wrap(client.key, getattr(loaded, client.owner, None), client.method, make):
            _report_unseen(client)


def _is_loading(module: object) -> bool:
    return bool(getattr(getattr(module, "__spec__", None), "_initializing", False))


def _report_unseen(client: _Client) -> None:
    for recorder in _live():
        if client.key not in recorder.unseen:
            recorder.unseen.add(client.key)
            recorder.lost()
            logger.warning(
                "sharpit does not observe the outgoing calls of %s: it is not the plain function sharpit wraps "
                "(another tool may have wrapped it first)",
                client.key,
            )


class _LateImport(importlib.abc.MetaPathFinder):
    """Scoped to ``_WATCHED``: a client that the host imports after ``install()`` is wrapped as soon as it has loaded.
    It answers from the finders behind it, so another import hook still sees the import; without a recorder it is
    inert, and it stays on ``sys.meta_path``: taking it off could shift the list under a running import."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname not in _WATCHED or not _refs or self not in sys.meta_path:
            return None
        behind = sys.meta_path[sys.meta_path.index(self) + 1 :]
        specs = (f.find_spec(fullname, path, target) for f in behind if hasattr(f, "find_spec"))
        spec = next((s for s in specs if s is not None), None)
        with contextlib.suppress(Exception):  # a loader that takes no attribute: the client loads as it is
            _wrap_when_loaded(spec)
        return spec


def _wrap_when_loaded(spec: Any) -> None:
    exec_module = spec.loader.exec_module
    if getattr(exec_module, _PATCHED, False):  # a loader that another probe already met
        return

    @functools.wraps(exec_module)
    def load(module: Any) -> None:
        exec_module(module)
        if module.__name__ in _WATCHED:
            _client_loaded(module)

    setattr(load, _PATCHED, True)
    spec.loader.exec_module = load


def _client_loaded(module: Any) -> None:
    with contextlib.suppress(Exception):  # never an error into the host's import
        if not _LOCK.acquire(timeout=1):  # held by this thread, through a finalizer: the next attach wraps it
            return
        try:
            if _refs:
                _count_displaced()
                _wrap_loaded(just_loaded=module.__name__)
        finally:
            _LOCK.release()


_FINDER = _LateImport()
