"""Request correlation (spec §9): the current request, as the capture middleware set it, and sharpit's own marker."""

from __future__ import annotations

import secrets
from collections import deque
from collections.abc import Callable, Generator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeGuard
from urllib.parse import parse_qs

if TYPE_CHECKING:
    from sharpit.engine.capture.orm_journal import SessionMeter

MAX_UNDECIDED = 16


@dataclass(frozen=True)
class PagingContext:
    route: str  # as the route object has it: without the prefix of its mounts and included routers, not masked
    parameter_names: frozenset[str]
    page_size: int | None


def query_text(raw: object) -> str:
    """The raw query string; another type than the bytes ASGI names is the host's object, and none of it runs."""
    if isinstance(raw, bytes):
        return bytes.decode(raw, "latin-1")
    return str.__str__(raw) if isinstance(raw, str) else ""


def paging_of(scope: Mapping[str, Any]) -> PagingContext | None:
    route = scope.get("route")
    path = getattr(route, "path", None)
    dependant = getattr(route, "dependant", None)
    query_params = getattr(dependant, "query_params", ())
    names = frozenset(name for param in query_params if isinstance((name := getattr(param, "alias", None)), str))
    if not isinstance(path, str) or not names.intersection({"skip", "limit", "offset", "page", "page_size"}):
        return None
    values = parse_qs(query_text(scope.get("query_string")), keep_blank_values=True)
    size: int | None = None
    for name in ("limit", "page_size"):
        if name not in names or name not in values or len(values[name]) != 1:
            continue
        try:
            candidate = int(values[name][0])
        except (TypeError, ValueError):
            continue
        if candidate > 0:
            size = candidate
            break
    return PagingContext(path, names, size)


@dataclass
class RequestInfo:
    id: str
    context_id: str  # the installed sharpit context whose middleware created it (spec §6.2)
    method: str
    path: str  # masked
    endpoint: str | None
    started_ns: int
    finished_ns: int | None
    scope: MutableMapping[str, Any] | None = None
    paging: PagingContext | None = None
    template: Callable[[], str | None] | None = None  # the matched route, whole and masked; read on demand
    loads: dict[object, dict[str, Any]] = field(default_factory=dict[object, dict[str, Any]])
    # the request's ASGI call has returned or raised: dependency teardown and background tasks are done, and only a task
    # or a thread that the request left behind still runs with this request as its own
    call_returned: bool = False
    sampled: bool = True  # whether the request is recorded in full: decided once, when it arrives
    # of a request that is not sampled: it left a failed or slow event, so its own event is kept as that one's parent
    rescued: bool = False
    unchecked: bool = False  # of a request that is not sampled: a check of its values was skipped
    # of a request that is not sampled: records its work that failed only if the request fails (``record_if_failed``)
    undecided: deque[Callable[[], None]] | None = None
    # what each ORM session did for this request, by the session's state; offered when the request ends. A lambda: every
    # request builds it, and calling ``dict[...]`` costs several times more
    orm_sessions: dict[Any, SessionMeter] = field(default_factory=lambda: {})
    # monotonic perf_counter_ns of the last response body byte (None when no full response body completed)
    response_ended_ns: int | None = None
    # monotonic perf_counter_ns when the ASGI call returned or raised (after background tasks and dependency exits)
    call_ended_ns: int | None = None
    # monotonic perf_counter_ns when FastAPI yield dependency teardown began (after BackgroundTasks)
    dependency_exit_ns: int | None = None
    # exception class name and origin when an uncaught error escaped the ASGI call after responseEndedAt
    after_response_error: str | None = None
    after_response_error_origin: str | None = None


REQUEST: ContextVar[RequestInfo | None] = ContextVar("sharpit_request", default=None)
# the running test as the pytest plugin tags it: (nodeid, attempt, phase); None outside a test (spec 0.3.0 §6.4)
TEST: ContextVar[tuple[str, int, str] | None] = ContextVar("sharpit_test", default=None)
INTERNAL: ContextVar[bool] = ContextVar("sharpit_internal", default=False)


def left_out(info: RequestInfo | None) -> TypeGuard[RequestInfo]:
    """Whether work done now belongs to a request that is not sampled. The decision ends with the request: what a task
    or a thread does after it is recorded, as work outside a request is. A background task still runs in its request."""
    return info is not None and not info.sampled and not info.call_returned


def children_wanted(info: RequestInfo | None, failed_or_slow: bool) -> bool:
    """Whether an event of ``info``'s work is recorded (BootUI ``context.sampled() || failedOrSlow``). Work outside a
    request has no decision: it is always recorded."""
    if not left_out(info):
        return True
    info.rescued = info.rescued or failed_or_slow
    return failed_or_slow


def keep_request(request_id: str | None) -> None:
    """Keep the event of the current request when it is ``request_id``: a failed or slow event of it was kept."""
    info = REQUEST.get()
    if info is not None and info.id == request_id:
        info.rescued = True


def request_ended(request_id: str | None) -> bool:
    """Whether the current request is ``request_id`` and has ended: work that began in it is recorded when it ends."""
    info = REQUEST.get()
    return info is not None and info.id == request_id and info.call_returned


def record_if_failed(request_id: str | None, record: Callable[[], None]) -> None:
    """Call ``record`` when the current request is ``request_id`` and fails. The last ``MAX_UNDECIDED`` are kept: the
    work that failed a request is among its last."""
    info = REQUEST.get()
    if info is None or info.id != request_id:
        return
    if info.undecided is None:
        info.undecided = deque(maxlen=MAX_UNDECIDED)
    info.undecided.append(record)


def decide_failed(info: RequestInfo, failed: bool) -> None:
    """The request ended: record the work that waited for its outcome, or forget it."""
    undecided, info.undecided = info.undecided, None
    if undecided and failed:
        for record in undecided:
            record()


def new_request_id() -> str:
    return secrets.token_hex(8)


@contextmanager
def internal() -> Generator[None]:
    """Mark sharpit's own work (health checks, migration reads, OSV/EPSS calls) so listeners skip it."""
    token = INTERNAL.set(True)
    try:
        yield
    finally:
        INTERNAL.reset(token)
