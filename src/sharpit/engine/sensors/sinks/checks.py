"""The security checks of the ``security-sinks`` sensor: what an application asks of a library, without request values.

A check group watches named functions through the process-wide ``watch.hub``. Its reader answers what to report (a weak
algorithm's name) or None; a reported call becomes one row, visible at once: it holds no request value and needs no
second request to confirm it. Each group is switched off alone, with a reason, when it cannot be watched or when its
own errors reach the budget; request-value matching depends on no group.
"""

from __future__ import annotations

import re
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.frames import (
    first_application_frame,
    is_application_frame,
    is_event_loop_frame,
    is_hand_over_frame,
    is_runtime_frame,
)
from sharpit.engine.sensors.gaps import Gaps
from sharpit.engine.sensors.rows import HandOver
from sharpit.engine.sensors.sinks.libraries import CRYPTO, CRYPTODOME, CRYPTOGRAPHY, DIGESTS, XML_PARSERS
from sharpit.engine.sensors.sinks.watch import Watch, WatchHub, hub, module_name, moved

if TYPE_CHECKING:
    from sharpit.engine.sensors.sinks.drivers import DriverGroup

SECURITY_SINKS = "security-sinks"
APPLICATION = "application"
LIBRARY = "library"
UNKNOWN = "unknown"  # nobody who asked is left on the stack
WEAK_DIGEST = "weak digest"
WEAK_CIPHER = "weak cipher"
XML_PARSER = "XML parser with external entities"
KINDS = frozenset((WEAK_DIGEST, WEAK_CIPHER, XML_PARSER))
MAX_ERRORS = 100
MAX_ALGORITHM = 64
MAX_NAME = 200
MAX_FRAMES = 64
PLAIN = "not a plain str"
_NOT_ALGORITHM = re.compile(r"[^A-Za-z0-9/_.\-]")


@dataclass(frozen=True, slots=True)
class CheckRow:
    """``call_site``: the application's frame, or None; ``location``: the library's, when a library made the call."""

    kind: str
    target: str
    origin: str
    call_site: str | None
    location: str | None

    def journal_row(self, request: RequestInfo | None) -> dict[str, str | int | bool | None]:
        if request is not None and not request.sampled:
            request.rescued = True  # the row takes its route from the event of the request
        return {
            "source": SECURITY_SINKS,
            "kind": self.kind,
            "target": self.target,
            "origin": self.origin,
            "callSite": self.call_site,
            "location": self.location,
            "requestId": None if request is None else request.id,
            "at": time.time_ns() // 1_000_000,
            "threadName": _thread_name() if request is None else None,
        }


@dataclass(frozen=True, slots=True)
class GroupSpec:
    """Watches that go on and off together, and the kind of row they record unless a watch names its own."""

    id: str
    label: str
    kind: str
    watches: tuple[Watch, ...]
    unread: str = PLAIN  # why a call was not read, for the sensor's reason


# one group for each library: a function renamed in one of them leaves the checks of the others on
CHECK_GROUPS: tuple[GroupSpec, ...] = (
    GroupSpec("weak-digests", "weak digests", WEAK_DIGEST, DIGESTS),
    GroupSpec("cryptography-ciphers", "weak ciphers of cryptography", WEAK_CIPHER, CRYPTOGRAPHY),
    GroupSpec("crypto-ciphers", "weak ciphers of Crypto", WEAK_CIPHER, CRYPTO),
    GroupSpec("cryptodome-ciphers", "weak ciphers of Cryptodome", WEAK_CIPHER, CRYPTODOME),
    GroupSpec("xml-parsers", "XML parsers", XML_PARSER, XML_PARSERS),
)


@dataclass(frozen=True, slots=True)
class GroupStatus:
    label: str
    reason: str | None  # why the group is off; None while it is on
    waiting: tuple[str, ...]  # modules not imported yet
    errors: int
    runtime_calls: int  # made by the standard library or by sharpit: counted, not listed
    unread: int  # an argument was not of a type the group reads
    replaced: tuple[str, ...] = ()  # functions replaced after they were first watched, the earlier one still alive
    why_unread: str = PLAIN


def _thread_name() -> str:
    """``current_thread()`` would register a thread Python did not start, under the lock every thread start takes."""
    thread = getattr(threading, "_active", {}).get(threading.get_ident())
    return "unregistered" if thread is None else thread.name


def algorithm_text(name: str) -> str:
    return _NOT_ALGORITHM.sub("?", name[:MAX_ALGORITHM])


def frame_name(frame: FrameType) -> str:
    """``module:qualname``, printable and bounded."""
    name = f"{module_name(frame) or '?'}:{frame.f_code.co_qualname}"[:MAX_NAME]
    return name if name.isprintable() else "".join(char if char.isprintable() else "?" for char in name)


def _application_above(frame: FrameType) -> FrameType | None:
    """The first application frame that called ``frame``, never one that only runs the event loop below it."""
    above, depth = frame.f_back, 0
    while above is not None and depth < MAX_FRAMES and not is_event_loop_frame(above.f_code.co_filename):
        above, depth = above.f_back, depth + 1
    return first_application_frame(frame.f_back, MAX_FRAMES if above is None else depth)


def attribute(caller: FrameType | None) -> tuple[str, str | None, str | None] | None:
    """``(origin, call site, location)`` of a watched call, or None when Python or sharpit itself made it.

    Code that only calls what it was handed (a thread pool, ``functools``, ``asyncio``, anyio) is looked through: the
    check was asked for by whoever handed the function over. When that caller has left the stack, as for a task the
    event loop runs, the origin is unknown and the location names the code that made the call.
    """
    frame = caller
    while frame is not None and is_hand_over_frame(filename := frame.f_code.co_filename):
        frame = None if is_event_loop_frame(filename) else frame.f_back
    if frame is None:
        return UNKNOWN, None, None if caller is None else frame_name(caller)
    if is_application_frame(frame.f_code.co_filename):
        return APPLICATION, frame_name(frame), None
    if is_runtime_frame(frame.f_code.co_filename):
        return None
    above = _application_above(frame)
    return LIBRARY, None if above is None else frame_name(above), frame_name(frame)


class CheckGroup:
    """One group of one installed console; a ``watch.Watcher``.

    ``gaps`` is the session's ledger for a group that matches request values; a check without them keeps one of its own.
    shortcut: two threads counting at once may lose one count; the counts are advisory.
    """

    gap = "sinksOff"  # the reason of a group that cannot be watched

    def __init__(
        self,
        spec: GroupSpec,
        context_id: str,
        rows: HandOver,
        recheck: Callable[[], None],
        gaps: Gaps | None = None,
    ) -> None:
        self.gaps = Gaps() if gaps is None else gaps  # an empty ledger is falsy
        self.context_id = context_id
        self.watches = spec.watches
        self._spec = spec
        self._rows = rows
        self._recheck = recheck
        self._reason: str | None = None
        self._waiting: tuple[str, ...] = ()
        self._watched: dict[tuple[int, int], weakref.ref[CodeType]] = {}  # every live code object a watch ever had
        self._errors = 0
        self._last_error = ""
        self._runtime_calls = 0
        self._unread = 0

    @property
    def spent(self) -> bool:
        return self._errors >= MAX_ERRORS

    @property
    def status(self) -> GroupStatus:
        reason = (
            f"switched off after {MAX_ERRORS} internal errors, the last: {self._last_error}"
            if self.spent
            else self._reason
        )
        return GroupStatus(
            self._spec.label,
            reason,
            self._waiting,
            self._errors,
            self._runtime_calls,
            self._unread,
            self._replaced(),
            self._spec.unread,
        )

    def _replaced(self) -> tuple[str, ...]:
        """The watches whose name now leads to another function than one watched before that is still alive."""
        alive = [(position, code) for (position, _), ref in self._watched.items() if (code := ref()) is not None]
        elsewhere = {position for position, code in alive if moved(self.watches[position], code)}
        return tuple(self.watches[position].name for position in sorted(elsewhere))

    def settled(
        self, reason: str | None, waiting: tuple[str, ...], codes: tuple[tuple[int, CodeType], ...] = ()
    ) -> None:
        if reason is not None and self._reason is None:
            self.gaps[self.gap] += 1
        if self.gaps.running and {position for position, _ in codes} - {position for position, _ in self._watched}:
            self.gaps["lateImport"] += 1
        self._reason, self._waiting = reason, waiting
        # by identity: a reloaded function's code object is equal to the earlier one
        self._watched = {key: ref for key, ref in self._watched.items() if ref() is not None} | {
            (position, id(code)): weakref.ref(code) for position, code in codes
        }

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None:
        target = watch.read(*values)
        if target is None:
            return
        attribution = attribute(caller)
        if attribution is None:
            self._runtime_calls += 1
            return
        self._rows.put(
            CheckRow(watch.kind or self._spec.kind, algorithm_text(target), *attribution).journal_row(request)
        )

    def unread(self, caller: FrameType | None) -> None:
        del caller
        self._unread += 1
        self.gaps["unread"] += 1

    def failed(self, error: BaseException) -> None:
        if isinstance(error, (MemoryError, RecursionError)):
            return  # the host was at its limit: not an error of the check
        self._last_error = type(error).__name__  # never its message, which may quote the host's value
        self._errors += 1
        if self.spent:
            self.gaps[self.gap] += 1
            self._recheck()


class SecurityChecks:
    """The check groups of one installed console, switched together with the sensor.

    It stands for the sensor in the lane while request-value matching is not built, and listens to no audit event.
    """

    name = SECURITY_SINKS
    events: tuple[str, ...] = ()

    def __init__(
        self,
        context_id: str,
        rows: HandOver,
        specs: tuple[GroupSpec, ...] | None = None,
        watch_hub: WatchHub = hub,
        text_sinks: tuple[CheckGroup, ...] = (),
        drivers: tuple[DriverGroup, ...] = (),
    ) -> None:
        self._hub = watch_hub
        self._rows = rows
        self._on = False
        self._groups = {
            spec.id: CheckGroup(spec, context_id, rows, watch_hub.recheck)
            for spec in (CHECK_GROUPS if specs is None else specs)
        }
        self._text_sinks = text_sinks  # watched and switched as a group is, but they match request values
        self._drivers = drivers
        self._watchers = (*self._groups.values(), *text_sinks, *drivers)

    @property
    def groups(self) -> dict[str, GroupStatus]:
        return {name: group.status for name, group in self._groups.items()}

    @property
    def text_sinks(self) -> tuple[GroupStatus, ...]:
        return tuple(sink.status for sink in self._text_sinks)

    @property
    def replaced(self) -> list[str]:
        """The reasons of the request-value sinks and drivers a function of which was replaced since it was watched."""
        return [group.gap for group in (*self._text_sinks, *self._drivers) if group.status.replaced]

    def switch(self, on: bool) -> None:
        if on is self._on:
            return
        self._on = on
        if on:
            self._rows.open()
        for group in self._watchers:
            (self._hub.enable if on else self._hub.disable)(group)
        if not on:
            self._rows.close()

    def request_started(self) -> None:
        """Watch what the host imported since the last request."""
        if self._on and self._watchers:
            self._hub.refresh()

    def request_ended(self) -> None:
        """Look again while the request still counts as running: what it imported was not watched when it began."""
        self.request_started()
        self._rows.flush_some()

    def record(self, event: str, args: tuple[Any, ...]) -> tuple[Mapping[str, object], ...]:
        del event, args
        return ()
