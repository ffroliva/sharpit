"""Exceptions (F2, spec §7.2): exception groups by fingerprint, port of BootUI ``ExceptionStore``.

Three sources feed one store: the capture middleware (``request``), the wrapped exception handlers (``handler``) and
the log handler (``log``). One exception is recorded once per request: ``mark_seen`` stores the request id on the
exception, so a second source in the same request sees its own mark and skips it. Frames keep the file, function and
line only, never locals. Messages are masked, then cut, and their binding literals are scrubbed when shown.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import os
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Generator
from typing import Any

from sharpit.engine import otel
from sharpit.engine.capture.correlation import INTERNAL, RequestInfo
from sharpit.engine.capture.frames import is_application_frame
from sharpit.engine.capture.journal import JournalSink
from sharpit.engine.capture.streams import ChangeStream
from sharpit.engine.masking import MASK, Masker
from sharpit.engine.sqla.dialect_source import exception_dialect
from sharpit.engine.sqltext import Dialect, error_text, exception_leaves, host_error_text, is_database_exception

MAX_MESSAGE = 2000
MAX_CAUSE_DEPTH = 8  # ExceptionStore.MAX_CAUSE_DEPTH: the panel's causes and the journal event's types walk this deep
MAX_TYPES = 16  # ExceptionPayload.MAX_TYPES
_BASE_TYPES = frozenset(
    {BaseException, Exception, object}
)  # BootUI skips Throwable, Exception, RuntimeException, Error
STATUSES = ("OPEN", "ACKNOWLEDGED", "RESOLVED")
GROUP_KEYS = (
    "id", "exceptionClassName", "message", "count", "firstSeen", "lastSeen", "location", "applicationException",
    "lastThread", "lastRequestMethod", "lastRequestPath", "lastHandler", "lastSource", "lastTraceId", "status",
    "regressionCount", "errorContract", "lastRequestId", "lastExecutionId",
)  # fmt: skip

_FALLBACK_MAX = 64
# exceptions that refuse attributes: (id, store slot) -> mark; no reference, so frames are not kept alive (spec §7.2)
_FALLBACK: dict[tuple[int, str], str] = {}
_FALLBACK_LOCK = threading.Lock()
_MARK_LOCK = threading.Lock()  # one check-then-set of a mark at a time: an exception logged on two threads counts once
# set while this thread holds a store, fallback or mark lock: a record from a finalizer then is dropped, not deadlocked
_BUSY = threading.local()
_TOKENS = itertools.count()
_SLOTS = itertools.count()


@contextlib.contextmanager
def _guarded(lock: threading.Lock) -> Generator[None]:
    prior = getattr(_BUSY, "on", False)
    _BUSY.on = True
    try:
        with lock:
            yield
    finally:
        _BUSY.on = prior


def _mark(exc: BaseException, slot: str) -> str | None:
    mark = getattr(exc, f"__sharpit_seen{slot}__", None)
    if isinstance(mark, str):
        return mark
    return _FALLBACK.get((id(exc), slot))


def _set_mark(exc: BaseException, slot: str, mark: str) -> None:
    try:
        setattr(exc, f"__sharpit_seen{slot}__", mark)
    except (AttributeError, TypeError):
        with _guarded(_FALLBACK_LOCK):
            _FALLBACK.pop((id(exc), slot), None)
            _FALLBACK[(id(exc), slot)] = mark
            while len(_FALLBACK) > _FALLBACK_MAX:
                del _FALLBACK[next(iter(_FALLBACK))]


def _seen_already(prior: str | None, request_id: str | None) -> bool:
    """Outside a request, an exception already marked is the server's own log of one that escaped a request (uvicorn's
    "Exception in ASGI application"): not new."""
    return prior is not None if request_id is None else prior == request_id


def mark_seen(exc: BaseException, request_id: str | None, slot: str = "") -> bool:
    """True the first time ``exc`` is seen in this request by the store owning ``slot``."""
    if _seen_already(_mark(exc, slot), request_id):  # the common repeat: no lock, no host lookup under one
        return False
    with _guarded(_MARK_LOCK):  # only the first sighting: the mark is read again here, then set, as one step
        if _seen_already(_mark(exc, slot), request_id):
            return False
        _set_mark(exc, slot, f"~{next(_TOKENS)}" if request_id is None else request_id)
        return True


def unknown_group(group_id: str) -> str:
    return f"Unknown exception group '{group_id}'"


def _frames(exc: BaseException, limit: int | None = None) -> list[dict[str, Any]]:
    """Innermost first, capped to the innermost ``limit``; names and lines only."""
    walked = list(traceback.walk_tb(exc.__traceback__))
    walked.reverse()
    return [
        {
            "declaringClass": frame.f_globals.get("__name__", "?"),
            "methodName": frame.f_code.co_qualname,
            "fileName": os.path.basename(frame.f_code.co_filename),
            "lineNumber": line,
            "applicationFrame": is_application_frame(frame.f_code.co_filename),
        }
        for frame, line in walked[:limit]
    ]


def _chosen(frames: list[dict[str, Any]]) -> dict[str, Any] | None:
    """BootUI ``location``: the first application frame, else the innermost frame."""
    return next((f for f in frames if f["applicationFrame"]), frames[0] if frames else None)


def fingerprint(exc: BaseException, frames: list[dict[str, Any]] | None = None) -> str:
    """The class and the place it came from (``frames``: the uncapped walk); equal fingerprints share a group."""
    frame = _chosen(_frames(exc) if frames is None else frames)
    name = class_name(type(exc))
    return name if frame is None else f"{name}\n{frame['declaringClass']}:{frame['methodName']}:{frame['lineNumber']}"


def _types(exc: BaseException) -> list[str]:
    """BootUI ``exceptionTypes``: class and superclass names, the deepest cause first (the exception itself last),
    capped at ``MAX_TYPES``, without messages. The chain is the exception's own, ``MAX_CAUSE_DEPTH`` causes deep; an
    exception group is already its first leaf here, so the other leaves add no types."""
    names: list[str] = []
    for current in reversed([exc, *_causes(exc, [], MAX_CAUSE_DEPTH)]):
        for cls in type(current).__mro__:
            name = class_name(cls)
            if cls not in _BASE_TYPES and name not in names:
                names.append(name)
    return names[:MAX_TYPES]


def class_name(cls: type) -> str:
    return cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"


def _causes(exc: BaseException, extra: list[BaseException], limit: int = MAX_CAUSE_DEPTH) -> list[BaseException]:
    """``__cause__``, else an unsuppressed ``__context__``; cycle-safe, then other group leaves; ``limit`` at most."""
    seen = {id(exc)}
    found: list[BaseException] = []
    current = exc
    while len(found) < limit:
        following = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if following is None or id(following) in seen:
            break
        seen.add(id(following))
        found.append(following)
        current = following
    return (found + [e for e in extra if id(e) not in seen])[:limit]


def _common(frames: list[dict[str, Any]], enclosing: list[dict[str, Any]]) -> int:
    """Frames a cause shares with the enclosing trace, counted from the outermost end (Java's ``... n more``)."""
    common = 0
    for mine, theirs in zip(reversed(frames), reversed(enclosing), strict=False):  # unequal lengths are normal
        if mine != theirs:
            break
        common += 1
    return common


def _shown_thread(name: str | None, masker: Masker) -> str | None:
    return None if name is None else masker.mask_name(name)


class _Group:
    def __init__(self, gid: str, class_name: str, now_ms: int) -> None:
        self.id = gid
        self.class_name = class_name
        self.first_seen = now_ms
        self.last_seen = now_ms
        self.order = 0  # ns-free ordering: a counter, so eviction never ties on a coarse clock
        self.message: str | None = None
        self.location: str | None = None
        self.application = False
        self.frames: list[dict[str, Any]] = []
        self.causes: list[dict[str, Any]] = []
        self.occurrences: deque[dict[str, Any]] = deque()
        self.count = 0
        self.status = "OPEN"
        self.regressions = 0

    def summary(self, masker: Masker) -> dict[str, Any]:
        last = self.occurrences[0] if self.occurrences else {}
        return {
            "id": self.id,
            "exceptionClassName": self.class_name,
            "message": masker.scrub_literals(self.message),
            "count": self.count,
            "firstSeen": self.first_seen,
            "lastSeen": self.last_seen,
            "location": self.location,
            "applicationException": self.application,
            "lastThread": _shown_thread(last.get("thread"), masker),
            "lastRequestMethod": last.get("requestMethod"),
            "lastRequestPath": last.get("requestPath"),
            "lastHandler": last.get("handler"),
            "lastSource": last.get("source"),
            "lastTraceId": last.get("traceId"),
            "status": self.status,
            "regressionCount": self.regressions,
            "errorContract": None,  # BootUI's Problem Details check is not ported
            "lastRequestId": last.get("traceId"),  # an occurrence's traceId is sharpit's request id
            "lastExecutionId": None,
        }


CAUGHT_UNAVAILABLE = "Caught exceptions are recorded by the sharpit agent's caught-exceptions sensor."


def caught_report() -> dict[str, Any]:
    """``CaughtExceptionsReport.unavailable``: no sensor in sharpit sees the exceptions application code caught."""
    return {
        "available": False,
        "unavailableReason": CAUGHT_UNAVAILABLE,
        "limitations": [],
        "settling": 0,
        "occurrences": 0,
        "findings": 0,
        "insufficient": 0,
        "partial": 0,
        "rows": [],
    }


def _location(chosen: dict[str, Any] | None) -> str | None:
    if chosen is None:
        return None
    return f"{chosen['declaringClass']}.{chosen['methodName']}({chosen['fileName']}:{chosen['lineNumber']})"


def _occurrence(
    now_ms: int,
    thread: str | None,
    request: RequestInfo | None,
    source: str,
    binding_diagnostics: list[dict[str, object]] | None,
    binding_diagnostics_truncated: bool,
) -> dict[str, Any]:
    method, path, handler, trace_id = _request_occurrence(request)
    occurrence = {
        "timestamp": now_ms,
        "thread": thread,
        "requestMethod": method,
        "requestPath": path,
        "handler": handler,
        "source": source,
        "traceId": trace_id,
        "requestId": trace_id,
        "bindingDiagnostics": binding_diagnostics or [],
        "bindingDiagnosticsTruncated": binding_diagnostics_truncated,
    }
    return occurrence


def _request_occurrence(request: RequestInfo | None) -> tuple[str | None, str | None, str | None, str | None]:
    if request is None:
        return None, None, None, None
    return request.method, request.path, request.endpoint, request.id


CUT_WORD_OMITTED = "[text not shown: cut inside a value that may be secret]"


def without_cut_word(masked: str, cap: int) -> str:
    """The masked head of a text that was cut first, without its last word when ``cap`` can reach it: the start of a cut
    key looks like no key. A last word that ends in the mask has nothing left to show; one longer than ``cap`` is no
    key, and the caller's own cut ends it. When dropping the last word leaves no text, return a fixed note instead."""
    if len(masked) >= 2 * cap or masked[-1].isspace() or masked.endswith(MASK):
        return masked
    kept = masked[: -len(masked.rsplit(None, 1)[-1])]
    return kept if kept.strip() else CUT_WORD_OMITTED


class ExceptionStore:
    """Bounded groups (oldest ``lastSeen`` evicted) with bounded occurrences each; thread-safe."""

    def __init__(
        self,
        max_groups: int,
        max_occurrences: int,
        max_frames: int,
        masker: Masker,
        application: Callable[[], Dialect | None],
    ) -> None:
        self.max_groups = max_groups
        self.max_occurrences = max_occurrences
        self.max_frames = max_frames
        self.masker = masker
        self.application = application
        self.unavailable_reason: str | None = None  # set by the wiring when request capture could not be added
        self.changes = ChangeStream()
        self._groups: dict[str, _Group] = {}
        self._lock = threading.Lock()
        self._order = itertools.count(1)
        self.journal: JournalSink | None = None  # set by the wiring: the runtime journal, when it is on
        self.context_id: str | None = None  # the installed context a request's id must belong to to be offered
        self._slot = f"_{next(_SLOTS)}"  # marks are per store: two installed apps each record an exception once

    def _message(self, text: str | None, error: BaseException | None = None) -> str | None:
        dialect = exception_dialect(error, self.application) if error is not None else self.application()
        shown = text[: 4 * MAX_MESSAGE] if text else None
        read_as = Dialect.UNSUPPORTED if dialect is None else dialect
        masked = None if shown is None else error_text(self.masker, shown, read_as)
        if masked and text and len(text) > 4 * MAX_MESSAGE:
            masked = without_cut_word(masked, MAX_MESSAGE)
        if masked is not None and len(masked) > MAX_MESSAGE:
            masked = masked[: MAX_MESSAGE - 1] + "…"
        return masked

    def _text(self, exc: BaseException, recorded: BaseException) -> str | None:
        dialect = exception_dialect(exc, self.application)
        rendered = host_error_text(self.masker, exc, recorded) or error_text(self.masker, exc, dialect)
        if rendered and len(rendered) > MAX_MESSAGE:
            return rendered[: MAX_MESSAGE - 1] + "…"
        return rendered

    def record(
        self,
        exc: BaseException,
        source: str,
        request: RequestInfo | None,
        thread: str | None,
        message_override: str | None = None,
        message_override_always: bool = False,
        binding_diagnostics: list[dict[str, object]] | None = None,
        binding_diagnostics_truncated: bool = False,
    ) -> None:
        if not isinstance(exc, Exception) or getattr(_BUSY, "on", False):  # CancelledError, KeyboardInterrupt
            return
        if not mark_seen(exc, request.id if request is not None else None, self._slot):
            return
        self._record(
            exc,
            source,
            request,
            thread,
            message_override,
            message_override_always,
            binding_diagnostics,
            binding_diagnostics_truncated,
        )
        self._signal()

    def _offer(self, build: Callable[[], dict[str, object]]) -> None:
        """Offer the event ``build`` makes. Built here, inside the guard and only when a journal is set (a disabled
        source still counts its drop), so a failing build or offer never costs the store its record."""
        journal = self.journal
        if journal is not None and not INTERNAL.get():  # sharpit's own work is never the application's
            with contextlib.suppress(Exception):  # publishing never disturbs capture
                journal.offer(build())

    def _record(
        self,
        exc: BaseException,
        source: str,
        request: RequestInfo | None,
        thread: str | None,
        message_override: str | None,
        message_override_always: bool,
        binding_diagnostics: list[dict[str, object]] | None,
        binding_diagnostics_truncated: bool,
    ) -> None:
        recorded, leaves = exc, exception_leaves(exc)
        exc, extra = (leaves[0], leaves[1:]) if leaves else (exc, [])
        walked = _frames(exc)  # one uncapped walk: fingerprint, location and applicationException agree
        frames = walked[: self.max_frames]
        causes = self._recorded_causes(exc, extra, frames, message_override_always, recorded)
        message = self._recorded_message(exc, message_override, message_override_always, recorded)
        key = fingerprint(exc, walked)
        chosen = _chosen(walked)
        now_ms = time.time_ns() // 1_000_000
        location = _location(chosen)
        occurrence = _occurrence(now_ms, thread, request, source, binding_diagnostics, binding_diagnostics_truncated)
        gid = hashlib.sha256(key.encode()).hexdigest()[:16]
        self._store_record(exc, gid, now_ms, message, frames, causes, location, chosen, occurrence)
        self._offer(lambda: self._event(exc, chosen, gid, occurrence, request))

    def _recorded_causes(
        self,
        exc: BaseException,
        extra: list[BaseException],
        frames: list[dict[str, Any]],
        message_override_always: bool,
        recorded: BaseException,
    ) -> list[dict[str, Any]]:
        causes: list[dict[str, Any]] = []
        for cause in _causes(exc, extra):
            cause_frames = _frames(cause, self.max_frames)
            causes.append(
                {
                    "exceptionClassName": class_name(type(cause)),
                    "message": None if message_override_always else self._text(cause, recorded),
                    "frames": cause_frames,
                    "commonFrames": _common(cause_frames, frames),
                }
            )
        return causes

    def _recorded_message(
        self, exc: BaseException, message_override: str | None, message_override_always: bool, recorded: BaseException
    ) -> str | None:
        message = None if message_override_always else self._text(exc, recorded)
        if message_override and (message_override_always or message is None) and not is_database_exception(exc):
            return self._message(message_override)
        return message

    def _store_record(
        self,
        exc: BaseException,
        gid: str,
        now_ms: int,
        message: str | None,
        frames: list[dict[str, Any]],
        causes: list[dict[str, Any]],
        location: str | None,
        chosen: dict[str, Any] | None,
        occurrence: dict[str, Any],
    ) -> None:
        with _guarded(self._lock):
            group = self._groups.get(gid)
            if group is None:
                group = self._groups[gid] = _Group(gid, class_name(type(exc)), now_ms)
            elif group.status == "RESOLVED":  # a regression: reopen; ACKNOWLEDGED stays as it is
                group.status = "OPEN"
                group.regressions += 1
            group.message, group.frames, group.causes = message, frames, causes
            group.location, group.application = location, chosen is not None and chosen["applicationFrame"]
            group.last_seen, group.order = now_ms, next(self._order)
            group.count += 1
            group.occurrences.appendleft(occurrence)
            while len(group.occurrences) > self.max_occurrences:
                group.occurrences.pop()
            if len(self._groups) > self.max_groups:
                del self._groups[min(self._groups.values(), key=lambda g: g.order).id]

    def _event(
        self,
        exc: BaseException,
        chosen: dict[str, Any] | None,
        gid: str,
        occurrence: dict[str, Any],
        request: RequestInfo | None,
    ) -> dict[str, object]:
        """BootUI's ``exception`` event (``ExceptionPayload`` and its envelope): the class, group, signature (the
        fingerprint without line numbers) and types; never the message, ``args`` or a frame."""
        name = class_name(type(exc))
        place = "" if chosen is None else f"\n{chosen['declaringClass']}:{chosen['methodName']}"
        owned = request is not None and request.context_id == self.context_id  # another install's request is not ours
        return {
            "source": "exception",
            "epochMillis": occurrence["timestamp"],
            "durationNanos": -1,
            "traceId": otel.current_trace_id(),
            "thread": occurrence["thread"],
            "requestId": request.id if request is not None and owned else None,
            "failedOrSlow": True,  # BootUI offers every exception event as failed
            "groupId": gid,
            "exceptionClass": name,
            "signature": hashlib.sha256(f"{name}{place}".encode()).hexdigest()[:16],
            "types": _types(exc),
            "logged": occurrence["source"] == "log",
        }

    def report(self) -> dict[str, Any]:
        with _guarded(self._lock):
            groups = sorted(self._groups.values(), key=lambda g: g.order, reverse=True)
            summaries = [g.summary(self.masker) for g in groups]
            total = sum(g.count for g in groups)
        return {
            "available": self.unavailable_reason is None,
            "unavailableReason": self.unavailable_reason,
            "maxGroups": self.max_groups,
            "totalExceptions": total,
            "groups": summaries,
            "caughtInCode": None,  # CaughtExceptionsSummaryDto: null without the caught-exceptions sensor
        }

    def request_occurrences(self, request_id: str) -> list[dict[str, Any]]:
        """``RequestProfileExceptionDto`` rows of one request, oldest first."""
        with _guarded(self._lock):
            found = [
                {
                    "exceptionClassName": g.class_name,
                    "message": self.masker.scrub_literals(g.message),
                    "location": g.location,
                    "timestamp": o["timestamp"],
                    "thread": _shown_thread(o["thread"], self.masker),
                    "handler": o["handler"],
                    "source": o["source"],
                    "bindingDiagnostics": o["bindingDiagnostics"],
                    "bindingDiagnosticsTruncated": o["bindingDiagnosticsTruncated"],
                }
                for g in self._groups.values()
                for o in g.occurrences
                if o["traceId"] == request_id
            ]
        return sorted(found, key=lambda r: r["timestamp"])

    def detail(self, gid: str) -> dict[str, Any] | None:
        with _guarded(self._lock):
            group = self._groups.get(gid)
            if group is None:
                return None
            return {
                "group": group.summary(self.masker),
                "frames": list(group.frames),
                "causes": [{**c, "message": self.masker.scrub_literals(c["message"])} for c in group.causes],
                "occurrences": [{**o, "thread": _shown_thread(o["thread"], self.masker)} for o in group.occurrences],
            }

    def set_status(self, gid: str, value: str | None) -> dict[str, Any] | None:
        """BootUI ``parseStatus`` (case-insensitive; a bad value raises before the group is looked up)."""
        status = (value or "").strip().upper()
        if status not in STATUSES:
            shown = "null" if value is None else value
            raise ValueError(f"Invalid status '{shown}'; expected one of OPEN, ACKNOWLEDGED, RESOLVED")
        with _guarded(self._lock):
            group = self._groups.get(gid)
            if group is None:
                return None
            group.status = status
            updated = group.summary(self.masker)
        self._signal()
        return updated

    def clear(self) -> None:
        with _guarded(self._lock):
            self._groups.clear()
        self._signal()

    def forget_request(self, request_id: str) -> None:
        """Request end: drop the fallback marks of exceptions that refuse attributes."""
        with _guarded(_FALLBACK_LOCK):
            for key in [k for k, mark in _FALLBACK.items() if k[1] == self._slot and mark == request_id]:
                del _FALLBACK[key]

    def _signal(self) -> None:
        with contextlib.suppress(Exception):  # a bad subscriber never breaks capture
            self.changes.signal()
