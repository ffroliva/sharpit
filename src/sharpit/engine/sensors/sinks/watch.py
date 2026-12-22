"""The process-wide watch of named Python functions: one ``sys.monitoring`` tool id, shaped like the audit hub.

A watcher names functions by module and qualified name. The hub looks the module up in ``sys.modules`` (it never imports
one), sets a local ``PY_START`` event on the function's code object, and hands the watcher the one argument the watch
names. Code the watch does not name costs nothing. The id is claimed when the first function is found and released, with
every local event, when nothing is left to watch.

The callback never raises into the host, never returns ``DISABLE``, takes no lock of the hub, and shares the audit
hub's busy flag, so neither can fire from inside the other. Watchers, code objects and frames are never kept: a dropped
application, a reloaded module and the watched call's arguments are freed as without a watch.
"""

from __future__ import annotations

import contextlib
import inspect
import sys
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from types import CodeType, FrameType, FunctionType, ModuleType
from typing import Any, Protocol, cast

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.sensors.allocator import MonitoringTool, MonitoringToolAllocator, allocator
from sharpit.engine.sensors.audit import BUSY

IDS_TAKEN = "sys.monitoring tool ids 3 and 4 are in use"
_STALL = "another monitoring tool listens to handled exceptions, beside which CPython can stall"
_READABLE = (str, bytes, int, bool, float)
_RESUMABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_TOOL_IDS = range(6)


@dataclass(frozen=True, slots=True)
class Argument:
    """One argument a watch reads: its value, of exactly one of the ``accepts`` types.

    ``accepts=None`` hands over the name of the value's type instead, and never touches the value. An ``optional``
    argument may be a key of the function's ``**`` parameter; it is read as None when the call does not pass it.
    """

    name: str
    accepts: tuple[type, ...] | None = (str,)
    optional: bool = False
    accepted_ids: frozenset[int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        accepts = self.accepts or ()
        if any(kind not in _READABLE for kind in accepts):
            raise ValueError("a watch reads exact built-in types only: str, bytes, int, bool, float")
        # by id: comparing a type runs its metaclass's ``__eq__``, which is the host's code
        object.__setattr__(self, "accepted_ids", frozenset(map(id, accepts)))


@dataclass(frozen=True, slots=True)
class Watch:
    """One function to watch, and the arguments its reader needs: none, one or several.

    ``read`` gets one value per argument, in their order, and answers what the watcher records, or None. It belongs to
    the watch, not to an application: the hub holds the watcher weakly, never the watch. With ``own_calls`` off, a call
    made by the watched function's own top-level package is left out.
    """

    module: str
    qualname: str
    read: Callable[..., Any]
    arguments: tuple[Argument, ...] = ()
    own_calls: bool = True

    @property
    def name(self) -> str:
        return f"{self.module}.{self.qualname}"


class Watcher(Protocol):
    """What subscribes: one context's watches that go on and off together."""

    context_id: str
    watches: tuple[Watch, ...]

    @property
    def spent(self) -> bool:
        """Whether the watcher switched itself off for good."""
        ...

    def settled(self, reason: str | None, waiting: tuple[str, ...]) -> None:
        """``reason``: why nothing of it is watched, or None; ``waiting``: its modules not imported yet."""
        ...

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None: ...

    def unread(self) -> None:
        """A watched call with an argument that was not of an accepted type."""
        ...

    def failed(self, error: Exception) -> None: ...


@dataclass(slots=True)
class _Watched:
    code: weakref.ref[CodeType]
    routes: list[tuple[weakref.ref[Watcher], int]]  # the watcher, and which of its watches


def _function(module: object, qualname: str) -> object:
    """What ``qualname`` names in ``module``, read without running a module's or a class's ``__getattr__``."""
    found: object = module
    for part in qualname.split("."):
        if (found := inspect.getattr_static(found, part, None)) is None:
            return None
    if type(found) is staticmethod or type(found) is classmethod:
        return cast("staticmethod[..., object]", found).__func__
    return found


def _parameters(code: CodeType) -> tuple[str, ...]:
    return code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]


def find(watch: Watch) -> CodeType | str | None:
    """The watched function's code object; why it cannot be watched; or None while its module is not imported."""
    module = cast("object", sys.modules.get(watch.module))
    if module is None or not issubclass(type(module), ModuleType):
        return None
    function = _function(module, watch.qualname)
    if type(function) is not FunctionType:
        if getattr(inspect.getattr_static(module, "__spec__", None), "_initializing", False):
            return None  # another thread is still importing it: the function may be defined a moment later
        if function is None:
            return f"{watch.name} was not found"
        return f"{watch.name} is not a Python function, so its calls cannot be watched"
    code = function.__code__
    for argument in watch.arguments:
        if argument.name not in _parameters(code):
            return f"{watch.name} has no parameter named {argument.name}"
    return code


class WatchHub:
    def __init__(self, tools: MonitoringToolAllocator = allocator) -> None:
        self._tools = tools
        self._tool: MonitoringTool | None = None
        self._watchers: dict[int, weakref.ref[Watcher]] = {}  # by id(watcher)
        self._watched: dict[int, _Watched] = {}  # by id(code); replaced whole, the callback only reads it
        self._pending: tuple[str, ...] = ()  # modules a watcher waits for
        self._recheck = False  # something changed that only a new look at every watch settles
        self._lock = threading.Lock()

    def enable(self, watcher: Watcher) -> None:
        with self._lock:
            self._watchers[id(watcher)] = weakref.ref(watcher, self._gone)
            self._sync()

    def disable(self, watcher: Watcher) -> None:
        with self._lock:
            if self._watchers.pop(id(watcher), None) is not None:
                self._sync()

    def refresh(self) -> None:
        """Watch what was imported, reloaded or switched off since the last look: at the start of a host request.

        shortcut: a module replaced while the host still holds its old function is not seen until the next switch;
        compare every watched function per request when that matters.
        """
        if not self._recheck:
            for name in self._pending:
                if name in sys.modules:
                    break
            else:
                return
        self._sync_unless_busy()

    def recheck(self) -> None:
        """Ask for a new look at the next ``refresh``; safe inside the callback, where the lock is not taken."""
        self._recheck = True

    def _gone(self, _ref: object) -> None:
        """A watcher or a watched code object was freed, on whichever thread ran the collector."""
        self._recheck = True
        self._sync_unless_busy()

    def _sync_unless_busy(self) -> None:
        if self._lock.acquire(blocking=False):
            try:
                self._sync()
            finally:
                self._lock.release()

    def _sync(self) -> None:
        """Bring the local events in line with the watchers; the caller holds the lock. Never raises: a host whose
        monitoring behaves in a way this does not know loses the watch, not its start-up or a request."""
        try:
            self._settle()
        except Exception as error:  # noqa: BLE001
            self._watched, self._pending = {}, ()
            tool, self._tool = self._tool, None
            for ref in self._watchers.values():
                if (watcher := ref()) is not None:
                    watcher.settled(f"watching failed: {type(error).__name__}", ())
            if tool is not None:
                with contextlib.suppress(Exception):  # the first error is the one reported
                    tool.release()

    def _settle(self) -> None:
        self._recheck = False
        self._watchers = {key: ref for key, ref in self._watchers.items() if ref() is not None}
        wanted: dict[int, tuple[CodeType, _Watched]] = {}
        ready: list[tuple[Watcher, tuple[str, ...]]] = []
        pending: list[str] = []
        for ref in self._watchers.values():
            watcher = ref()
            if watcher is None or watcher.spent:
                continue
            codes, reason, waiting = self._look(watcher)
            pending += waiting
            if reason is not None or not codes:
                watcher.settled(reason, waiting)
                continue
            ready.append((watcher, waiting))
            for position, code in codes:
                entry = wanted.setdefault(id(code), (code, _Watched(weakref.ref(code, self._gone), [])))
                entry[1].routes.append((ref, position))
        self._pending = tuple(pending)
        taken = bool(wanted) and not self._claimed()
        for watcher, waiting in ready:
            watcher.settled(IDS_TAKEN if taken else None, waiting)
        self._arm({} if taken else wanted)

    def _look(self, watcher: Watcher) -> tuple[list[tuple[int, CodeType]], str | None, tuple[str, ...]]:
        codes: list[tuple[int, CodeType]] = []
        waiting: list[str] = []
        for position, watch in enumerate(watcher.watches):
            found = find(watch)
            if found is None:
                waiting.append(watch.module)
            elif isinstance(found, str):
                return [], found, ()
            else:
                if found.co_flags & _RESUMABLE:
                    self._recheck = True  # the other tool may come or go between two requests
                    if self._exceptions_monitored():
                        return [], f"{watch.name} is a coroutine or a generator, and {_STALL}", ()
                codes.append((position, found))
        return codes, None, tuple(dict.fromkeys(waiting))

    def _exceptions_monitored(self) -> bool:
        """Whether another tool listens to EXCEPTION_HANDLED: a watched coroutine or generator first entered at the
        recursion limit then stalls CPython 3.12 to 3.14."""
        if (monitoring := self._tools.monitoring) is None:
            return False
        own = None if self._tool is None else self._tool.tool_id
        for tool_id in _TOOL_IDS:
            if (
                tool_id != own
                and monitoring.get_tool(tool_id) is not None
                and monitoring.get_events(tool_id) & monitoring.events.EXCEPTION_HANDLED
            ):
                return True
        return False

    def _claimed(self) -> bool:
        if self._tool is None and (tool := self._tools.claim()) is not None:
            tool.on_event(tool.monitoring.events.PY_START, self._started)
            self._tool = tool
        return self._tool is not None

    def _arm(self, wanted: dict[int, tuple[CodeType, _Watched]]) -> None:
        before, self._watched = self._watched, {key: watched for key, (_, watched) in wanted.items()}
        tool = self._tool
        if tool is None:
            return
        if not wanted:
            self._tool = None
            tool.release()
            return
        for key, watched in before.items():
            if key not in wanted and (code := watched.code()) is not None:
                tool.listen_local(code, 0)
        for code, _ in wanted.values():
            tool.listen_local(code, tool.monitoring.events.PY_START)

    def _started(self, code: CodeType, _offset: int) -> None:
        try:  # a raising callback would surface in the host's call
            watched = self._watched.get(id(code))
            if watched is None or BUSY.active or INTERNAL.get():
                return
            BUSY.active = True
            try:
                self._deliver(watched, sys._getframe(1))  # pyright: ignore[reportPrivateUsage]
            finally:
                BUSY.active = False
        except Exception:  # noqa: S110 - as above
            pass

    @staticmethod
    def _deliver(watched: _Watched, frame: FrameType) -> None:
        request = REQUEST.get()
        for ref, position in watched.routes:
            watcher = ref()
            if watcher is None or watcher.spent:
                continue
            if request is not None and request.context_id != watcher.context_id:
                continue
            try:
                watch = watcher.watches[position]
                value: object = frame.f_locals[watch.arguments[0].name]
                if id(type(value)) in watch.arguments[0].accepted_ids:
                    watcher.seen(watch, (value,), frame.f_back, request)
                else:
                    watcher.unread()
            except Exception as error:  # noqa: BLE001 - one watcher's error is its own
                watcher.failed(error)


hub = WatchHub()
