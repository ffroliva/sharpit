"""HTTP Exchanges (F1, spec §7.1): the bounded ring of served requests and its report.

Port of BootUI ``HttpExchangeBuffer`` and ``HttpExchangesService``. Rows are built and masked at capture time, so the
buffer never holds a raw secret; ``report()`` only filters and pages.
"""

from __future__ import annotations

import inspect
import re
import threading
import types
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sharpit.engine.capture.correlation import RequestInfo, query_text
from sharpit.engine.capture.journal_events import (
    AFTER_RESPONSE_ERROR,
    AFTER_RESPONSE_ERROR_ORIGIN,
    CALL_ENDED_AT,
    DEPENDENCY_EXIT_AT,
    RESPONSE_ENDED_AT,
)
from sharpit.engine.capture.routes import route_of
from sharpit.engine.capture.streams import ChangeStream
from sharpit.engine.masking import Masker
from sharpit.engine.paging import paged

MAX_PATH = 2048
MAX_QUERY = 2048
MAX_HEADERS = 50  # per side
MAX_VALUE = 1024

# HttpExchangeDto, in BootUI's record order; rows carry two more keys (``error``, ``endpoint``) for later panels
DTO_KEYS = (
    "id", "timestamp", "method", "path", "query", "uri", "status", "statusFamily", "durationMs", "responseSizeBytes",
    "remoteAddress", "principal", "sessionId", "traceId", "requestHeaders", "responseHeaders", "route", "routeSource",
    "requestId",
)  # fmt: skip
_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}", re.IGNORECASE)
EXCHANGES_LEFT_OUT = (
    "of the others only those kept for a reason such as a failure, a slow answer or a finding are listed."
)
_EMPTY_PAGE = {"total": 0, "matched": 0, "offset": 0, "limit": 0, "returned": 0, "hasMore": False}

RawHeaders = Sequence[tuple[bytes, bytes]]


def _cut(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 1] + "…"


def status_family(status: int) -> str:
    return f"{status // 100}xx" if 100 <= status < 600 else "unknown"


def _iso(epoch_ns: int) -> str:
    """ISO-8601 UTC with milliseconds and ``Z``, as Jackson writes an ``Instant``."""
    stamp = datetime.fromtimestamp(epoch_ns // 1_000_000_000, UTC).isoformat()[:19]  # cheaper than strftime
    return f"{stamp}.{epoch_ns // 1_000_000 % 1000:03d}Z"


def _headers(masker: Masker, raw: RawHeaders) -> list[dict[str, Any]]:
    grouped: dict[str, list[str]] = {}
    for name, value in raw[:MAX_HEADERS]:
        grouped.setdefault(name.decode("latin-1"), []).append(value.decode("latin-1"))
    rows: list[dict[str, Any]] = []
    for name in sorted(grouped, key=str.lower):
        values, masked = masker.mask_header(name, grouped[name])  # mask first: a cut must not hide a secret
        rows.append({"name": _cut(name, MAX_VALUE), "values": [_cut(v, MAX_VALUE) for v in values], "masked": masked})
    return rows


def traceparent_id(request_headers: RawHeaders) -> str | None:
    """The trace id of a valid W3C ``traceparent`` (non-zero), else ``None``."""
    for name, value in request_headers:
        if name == b"traceparent":
            match = _TRACEPARENT.fullmatch(value.decode("latin-1").strip())
            if match and match.group(1).strip("0"):
                return match.group(1).lower()
            break
    return None


def trace_id(request_headers: RawHeaders, request_id: str) -> str:
    """The exchange row's trace id: the ``traceparent``'s, else the request id."""
    return traceparent_id(request_headers) or request_id


def _plain(obj: object, name: str, kind: type) -> Any:
    """``obj.name`` when it is plain data of exactly ``kind``; never runs a property, descriptor or ``__getattr__``.
    A ``__slots__`` field is read through its C member descriptor, which runs no application code."""
    value = inspect.getattr_static(obj, name, None)
    if type(value) is types.MemberDescriptorType:
        try:
            value = value.__get__(obj, type(obj))
        except AttributeError:  # an unset slot
            return None
    return value if type(value) is kind else None


def _simple_user(cls: type) -> type | None:
    """Starlette's ``SimpleUser`` in ``cls``'s MRO, found from the classes' own dicts, else None."""
    for base in cls.__mro__:
        if vars(base).get("__module__") == "starlette.authentication" and _TYPE_NAME.__get__(base) == "SimpleUser":
            return base
    return None


_TYPE_NAME = type.__dict__["__name__"]


def _user_name(user: object) -> str | None:
    """``scope["user"]``'s name, read as plain data only.

    Starlette's ``SimpleUser`` (or a subclass that keeps its ``is_authenticated`` and ``display_name``) gives its
    ``username``; any other user is named only when both are plain data, the flag exactly ``True``, the name a ``str``.
    """
    if user is None:
        return None
    simple = _simple_user(type(user))
    if simple is not None:
        own = vars(simple)
        if all(inspect.getattr_static(type(user), n, None) is own[n] for n in ("is_authenticated", "display_name")):
            return _plain(user, "username", str)  # those two properties only return True and this field
        return None
    if _plain(user, "is_authenticated", bool) is not True:
        return None
    return _plain(user, "display_name", str)


def exchange_row(
    masker: Masker,  # NOSONAR - keyword-only fields of one flat row, built once a request on the capture hot path
    *,
    request_id: str,
    started_epoch_ns: int,
    method: str,
    path: str,
    query_string: object,
    status: int,
    duration_ms: int,
    size: int,
    client: Sequence[object] | None,
    user: object,
    request_headers: RawHeaders,
    response_headers: RawHeaders,
    error: bool = False,
    endpoint: str | None = None,
    finished_epoch_ns: int | None = None,
    route: str | None = None,
    sampled: bool = True,
) -> dict[str, Any]:
    """One masked, capped row: the ``HttpExchangeDto`` keys plus ``error``, ``endpoint``, ``startNs`` and ``endNs``
    (epoch ns, for Live Activity's ordering and its after-the-response check). ``route`` is the matched template.
    ``childrenSampled``, as in the journal: false for a request kept only for how it, or work of it, ended."""
    shown_path = _cut(masker.mask_request_path(path), MAX_PATH)
    route_label, route_source = route_of(route, shown_path)
    raw_query = query_text(query_string)
    query = masker.mask_query(raw_query) if raw_query else None
    query = None if query is None else _cut(query, MAX_QUERY)
    name = _user_name(user)
    principal = None if name is None else masker.mask("principal", name)[0]
    return {
        "id": request_id,
        "timestamp": _iso(started_epoch_ns),
        "method": method,
        "path": shown_path,
        "query": query,
        "uri": shown_path + (f"?{query}" if query else ""),
        "status": status,
        "statusFamily": status_family(status),
        "durationMs": duration_ms,
        "responseSizeBytes": size,
        "remoteAddress": str(client[0]) if client else None,
        "principal": principal,
        "sessionId": None,  # Starlette sessions are signed cookies with no id
        "traceId": trace_id(request_headers, request_id),
        "requestHeaders": _headers(masker, request_headers),
        "responseHeaders": _headers(masker, response_headers),
        "route": route_label,
        "routeSource": route_source,
        "requestId": request_id,
        "error": error,
        "endpoint": endpoint,
        "startNs": started_epoch_ns,
        "childrenSampled": sampled,
        "endNs": finished_epoch_ns if finished_epoch_ns is not None else started_epoch_ns + duration_ms * 1_000_000,
    }


def http_event(
    info: RequestInfo,
    request_headers: RawHeaders,
    started_epoch_ns: int,
    status: int,
    template: str | None,
    no_route: bool = False,
) -> dict[str, str | int | bool | None]:
    """The ``http`` journal event of one finished request (BootUI ``RequestCorrelationFilter.publish``): the envelope
    and ``HttpPayload`` fields plus the route label the insights read. Metadata only: no header, query, body or
    client; ``path`` is the already-masked path, cut to ``MAX_PATH`` like the exchange row. ``traceId`` is the
    ``traceparent``'s only (BootUI's MDC trace id is null without tracing). Deviations from BootUI: the envelope's
    ``executionId``, ``threadKind`` and ``failedOrSlow`` are absent; ``HttpPayload``'s ``resources``, ``timing`` and
    ``asyncStarted`` are not ported, except ``timing.startNanos``, written flat as ``startNanos`` (the request's
    ``perf_counter_ns`` start, the clock of the sql event's ``completedNanos``; the journal holds flat scalars);
    ``route`` is an extra label (BootUI derives it at read time with ``RouteLabel.of``); ``operation`` is null;
    ``path`` carries path-parameter values as ``HttpPayload.path`` does (masked at read);
    ``responseEndedAt`` is the monotonic ``perf_counter_ns`` of the last response body byte (``None`` when no full
    response body completed), next to ``callEndedAt`` (when the ASGI call returned or raised); ``durationNanos`` ends
    with it, so it includes handing the last body part to the server;
    ``childrenSampled`` is present only when it is false: a request the sampler left out, kept because of how it ended;
    ``noRoute`` is present only when it is true: a 404 that no declared route gave.
    ``started_ns`` and ``finished_ns`` are monotonic."""
    route, _ = route_of(template, info.path)
    event: dict[str, str | int | bool | None] = {
        "source": "http",
        "epochMillis": started_epoch_ns // 1_000_000,
        "durationNanos": max(0, (info.finished_ns or info.started_ns) - info.started_ns),
        "startNanos": info.started_ns,
        RESPONSE_ENDED_AT: info.response_ended_ns,
        CALL_ENDED_AT: info.call_ended_ns,
        "traceId": traceparent_id(request_headers),
        "thread": threading.current_thread().name,
        "requestId": info.id,
        "method": info.method,
        "path": _cut(info.path, MAX_PATH),
        "routeTemplate": template,
        "operation": None,
        "status": status,
        "route": f"{info.method} {route}",
    }
    if info.dependency_exit_ns is not None:
        event[DEPENDENCY_EXIT_AT] = info.dependency_exit_ns
    if info.after_response_error is not None:
        event[AFTER_RESPONSE_ERROR] = info.after_response_error
    if info.after_response_error_origin is not None:
        event[AFTER_RESPONSE_ERROR_ORIGIN] = info.after_response_error_origin
    if not info.sampled:
        event["childrenSampled"] = False
    if no_route:
        event["noRoute"] = True
    return event


def failed_or_slow(status: int, duration_ms: int, threshold_ms: int) -> bool:
    """``RequestSlowThreshold.isFailedOrSlow``: a 5xx response, or a request at or above a positive threshold."""
    return status >= 500 or 0 < threshold_ms <= duration_ms


def unavailable_report(reason: str) -> dict[str, Any]:
    """``HttpExchangesReport.unavailable``."""
    return {
        "total": 0,
        "recorded": 0,
        "hiddenSelf": 0,
        "exchanges": [],
        "page": dict(_EMPTY_PAGE),
        "unavailableReason": reason,
        "retention": None,
    }


class HttpExchangeBuffer:
    """``deque(maxlen)`` behind a lock; ``hidden_self`` counts sharpit's own requests, which are never stored."""

    def __init__(self, max_exchanges: int) -> None:
        self._rows: deque[dict[str, Any]] = deque(maxlen=max_exchanges)
        self._lock = threading.Lock()
        self.hidden_self = 0
        self.evicted = 0
        self.unavailable_reason: str | None = None  # set by the wiring when the middleware could not be added
        self.changes = ChangeStream()

    def add(self, row: dict[str, Any]) -> None:
        with self._lock:
            if len(self._rows) == self._rows.maxlen:
                self.evicted += 1
            self._rows.append(row)
        self.changes.signal()

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()
        self.changes.signal()

    def count_hidden_self(self) -> None:
        with self._lock:
            self.hidden_self += 1

    def rows(self) -> list[dict[str, Any]]:
        """The stored rows, oldest first, internal keys included."""
        with self._lock:
            return list(self._rows)

    def _retention(self) -> dict[str, Any]:
        """``CaptureRetentionDto``, under the lock: a plain ring, no reserved share and no slow threshold."""
        return {
            "applicationManaged": False,
            "capacity": self._rows.maxlen,
            "reservedCapacity": None,
            "retained": len(self._rows),
            "reserved": None,
            "evicted": self.evicted,
            "slowThresholdMillis": None,
        }

    def snapshot(self) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
        """The stored rows (oldest first), the hidden self count and the retention, read together."""
        with self._lock:
            return list(self._rows), self.hidden_self, self._retention()

    def get(self, request_id: str) -> dict[str, Any] | None:
        """The stored row (``error`` and ``endpoint`` included), or ``None`` once evicted."""
        with self._lock:
            return next((r for r in reversed(self._rows) if r["id"] == request_id), None)

    def report(
        self,
        q: str | None,
        method: str | None,
        status_class: str | None,
        offset: int | None,
        limit: int | None,
        route: str | None = None,
    ) -> dict[str, Any]:
        if self.unavailable_reason is not None:
            return unavailable_report(self.unavailable_reason)
        stored, hidden, retention = self.snapshot()
        rows = stored[::-1]  # newest first
        wanted_method = (method or "").strip().upper()
        wanted_family = (status_class or "").strip()
        wanted_route = (route or "").strip()
        filtered = [
            r
            for r in rows
            if (not wanted_method or r["method"].upper() == wanted_method)
            and (not wanted_family or r["statusFamily"] == wanted_family)
            and (not wanted_route or r["route"] == wanted_route)
        ]
        # HttpExchangesService.matchesQuery: path, query, uri and traceId; the method has its own filter
        page_rows, page = paged(filtered, q, offset, limit, lambda r: (r["path"], r["query"], r["uri"], r["traceId"]))
        page["total"] = len(rows)  # PagedList: total counts every visible row, matched the filtered ones
        return {
            "total": len(rows),
            "recorded": len(rows) + hidden,  # BootUI: every captured exchange, self traffic included
            "hiddenSelf": hidden,
            "exchanges": [{k: r[k] for k in DTO_KEYS} for r in page_rows],
            "page": page,
            "unavailableReason": None,
            "retention": retention,
        }
