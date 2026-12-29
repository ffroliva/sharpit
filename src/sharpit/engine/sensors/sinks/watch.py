"""The process-wide watch of named Python functions: one ``sys.monitoring`` tool id, shaped like the audit hub.

A watcher names functions by module and qualified name. The hub looks the module up in ``sys.modules`` (never importing
it), sets a local ``PY_START`` event on the function's code object, and hands the watcher the arguments the watch names:
their value when it is of an exact built-in type or of the one library type named, or the name of their type. Code the
watch does not name costs nothing.
The id is claimed when the first function is found and released, with every local event, when nothing is left to watch.

The callback never raises an error of its own into the host, never returns ``DISABLE``, takes no lock, and shares the
audit hub's busy flag, so neither can fire from inside the other. What a signal handler or another thread raises while
the callback runs (a Ctrl+C, a timeout) is the host's and passes through. Watchers, code objects and frames are never
kept: a dropped application, a reloaded module and the watched call's arguments are freed as without a watch.

Python 3.12 builds a dictionary of all the call's locals when a watch names an argument, and keeps it on the frame until
the call returns; it is emptied before the callback ends. Python refills it before it runs a trace function or writes
locals back, so no variable of the host changes. From 3.13 on, only the arguments a watch names are read.
"""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import opcode
import os
import sys
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from types import CodeType, FrameType, FunctionType, ModuleType
from typing import Any, NamedTuple, Protocol, cast

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.sensors.allocator import MonitoringTool, MonitoringToolAllocator, allocator
from sharpit.engine.sensors.audit import BUSY
from sharpit.engine.sensors.gaps import Gaps

IDS_TAKEN = "sys.monitoring tool ids 3 and 4 are in use"
_STALL = "another monitoring tool listens to handled exceptions, beside which CPython can stall"
_READABLE = (str, bytes, int, bool, float)
_RESUMABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_TOOL_IDS = range(6)
_RAISE = opcode.opmap["RAISE_VARARGS"]
_OWN = __file__.removesuffix(os.path.join("engine", "sensors", "sinks", os.path.basename(__file__)))  # sharpit/
_PYTHON = (os.path.dirname(os.__file__) + os.sep, "<frozen ")
_type_name = type.__dict__["__name__"].__get__  # a metaclass may define a ``__name__`` of its own
_mro = type.__dict__["__mro__"].__get__
# past a ``get`` of the globals' own class
_global = cast("Callable[[dict[str, Any], str], object]", dict.get)  # pyright: ignore[reportUnknownMemberType]
# the type of a module that ``LazyLoader`` prepared, until its body has run; any look at an attribute runs it
_LAZY = getattr(importlib.util, "_LazyModule", None)
_UNREAD = object()
_identity = object.__hash__  # one per live object, as ``id()``, which is an audit event the sensor's hook receives
_UNSHARED = 3  # references to a frame's 3.12 locals dictionary while only this callback uses it


@dataclass(frozen=True, slots=True)
class Argument:
    """One argument a watch reads: its value, of exactly one of the ``accepts`` types.

    ``accepts=None`` hands over the name of the value's type instead, and never touches the value. An ``optional``
    argument may be a key of the function's ``**`` parameter; it is read as None when the call does not pass it.
    ``library``, a module and the name of a class in it, hands over the object when it is exactly of that class; the
    reader then takes what the object stores, and runs no code of it. With ``any_type``, a value of another type is read
    as None; without it, the call is counted as unread.
    """

    name: str
    accepts: tuple[type, ...] | None = (str,)
    optional: bool = False
    library: tuple[str, str] | None = None
    any_type: bool = False

    def __post_init__(self) -> None:
        accepts = self.accepts or ()
        if any(kind not in _READABLE for kind in accepts):
            raise ValueError("a watch reads exact built-in types only: str, bytes, int, bool, float")


class StandIn(NamedTuple):
    """The plain method a watched coroutine calls with the same arguments before it can wait: watched in its place while
    the coroutine cannot be (``_can_stall``).

    The class inherits the method, so instances of the ``other`` class call it too: another watch sees those calls.
    """

    qualname: str
    other: str


@dataclass(frozen=True, slots=True)
class Watch:
    """One function to watch, and the arguments its reader needs: none, one or several.

    ``read`` gets one value per argument, in their order, and answers what the watcher records, or None. It belongs to
    the watch, not to an application: the hub holds the watcher weakly, never the watch. With ``own_calls`` off, a call
    made by the watched function's own top-level package is left out; with ``requests_only``, one made outside a request
    is, before its frame is taken. ``kind`` is what the watcher records it as, when that differs from its other watches.
    ``stand_in`` is for a coroutine only.
    """

    module: str
    qualname: str
    read: Callable[..., Any]
    arguments: tuple[Argument, ...] = ()
    own_calls: bool = True
    kind: str | None = None
    requests_only: bool = False
    stand_in: StandIn | None = None

    @property
    def name(self) -> str:
        return f"{self.module}.{self.qualname}"


class Watcher(Protocol):
    """What subscribes: one context's watches that go on and off together."""

    context_id: str
    watches: tuple[Watch, ...]
    gaps: Gaps  # an error of a call is counted here before ``failed`` is told

    @property
    def spent(self) -> bool:
        """Whether the watcher switched itself off for good."""
        ...

    def settled(
        self, reason: str | None, waiting: tuple[str, ...], codes: tuple[tuple[int, CodeType], ...] = ()
    ) -> None:
        """``reason``: why nothing of it is watched, or None; ``waiting``: its modules not imported yet; ``codes``: what
        is watched now, and the coroutine a stand-in is watched for, each with the position of its watch, to be kept
        weakly if at all."""
        ...

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None: ...

    def unread(self, caller: FrameType | None) -> None:
        """A watched call with an argument that was not of an accepted type."""
        ...

    def failed(self, error: BaseException) -> None: ...


@dataclass(slots=True)
class _Watched:
    code: weakref.ref[CodeType]
    parameters: frozenset[str]
    keywords: str | None  # the name of its ``**`` parameter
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


def _keywords(code: CodeType) -> str | None:
    if not code.co_flags & inspect.CO_VARKEYWORDS:
        return None
    return code.co_varnames[len(_parameters(code)) + bool(code.co_flags & inspect.CO_VARARGS)]


def find(watch: Watch, qualname: str | None = None) -> CodeType | str | None:
    """The watched function's code object; why it cannot be watched; or None while its module has not run.

    ``qualname`` names another function of the module, to be read for the same arguments."""
    qualname = qualname or watch.qualname
    name = f"{watch.module}.{qualname}"
    module = cast("object", sys.modules.get(watch.module))
    if module is None or type(module) is _LAZY or not issubclass(type(module), ModuleType):
        return None
    function = _function(module, qualname)
    if type(function) is not FunctionType:
        if getattr(inspect.getattr_static(module, "__spec__", None), "_initializing", False):
            return None  # another thread is still importing it: the function may be defined a moment later
        if function is None:
            return f"{name} was not found"
        return f"{name} is not a Python function, so its calls cannot be watched"
    code = function.__code__
    for argument in watch.arguments:
        if argument.name not in _parameters(code) and not (argument.optional and _keywords(code)):
            return f"{name} has no parameter named {argument.name}"
    return code


def _overridden(module: str, qualname: str) -> bool:
    """Whether a class below the one ``qualname`` names has another method in this place; runs no code of a class."""
    owner, _, method = qualname.rpartition(".")
    top = _function(sys.modules.get(module), owner)
    kinds = [top] if isinstance(top, type) else []
    inherited = inspect.getattr_static(top, method, None)
    for kind in kinds:  # the list grows by the classes below each one
        below = type.__subclasses__(kind)
        if any(inspect.getattr_static(one, method, None) is not inherited for one in below):
            return True
        kinds += below
    return False


def _find_stand_in(watch: Watch) -> CodeType | None:
    """The code of the stand-in, or None without one that sees every call: it is missing or a coroutine too, or a
    subclass has a method of its own in its place."""
    if watch.stand_in is None:
        return None
    found = find(watch, watch.stand_in.qualname)
    if not isinstance(found, CodeType) or found.co_flags & _RESUMABLE:
        return None
    return None if _overridden(watch.module, watch.stand_in.qualname) else found


def moved(watch: Watch, code: CodeType) -> bool:
    """Whether the calls of ``watch`` no longer lead to ``code``, which was watched for it."""
    return find(watch) is not code and _find_stand_in(watch) is not code


def _is_a(value: object, kind: type | None) -> bool:
    """``isinstance`` that runs no code of the value's class or metaclass."""
    for base in _mro(type(value)):  # noqa: SIM110 - no generator
        if base is kind:
            return True
    return False


def library_type(module: str, name: str) -> type | None:
    """The class an imported library holds under ``name``, or None; never imports it or runs its ``__getattr__``."""
    found = sys.modules.get(module)
    return found.__dict__.get(name) if type(found) is ModuleType else None


def _read_keyword(argument: Argument, passed: dict[object, object]) -> object:
    """``_read`` for a keyword of the function's ``**`` parameter; None when the call does not pass it."""
    for key in passed:  # a key may be of a str subclass with its own ``__eq__``, which a lookup would run
        if type(key) is str and key == argument.name:
            return _read(argument, passed[key])
    return None


def _read(argument: Argument, value: object) -> object:
    """What the watch gets for ``argument``, or ``_UNREAD``; runs no code of the value, its type or a keyword."""
    if argument.library is not None:
        return value if type(value) is library_type(*argument.library) else _UNREAD
    if argument.accepts is None:
        name = _type_name(type(value))
        return name if type(name) is str else _UNREAD
    kind = type(value)
    for accepted in argument.accepts:
        if kind is accepted:  # not ``in``, which runs a metaclass's ``__eq__``; not ``id()``, which is an audit event
            return value
    return None if argument.any_type else _UNREAD


def module_name(frame: FrameType) -> str | None:
    """The frame's ``__name__`` when it is an exact string: a module's globals are the host's objects."""
    name = _global(frame.f_globals, "__name__")
    return name if type(name) is str else None


def _same_package(caller: FrameType | None, module: str) -> bool:
    name = None if caller is None else module_name(caller)
    return name is not None and name.partition(".")[0] == module.partition(".")[0]


def library_argument(caller: FrameType | None, package: str, name: str) -> str | None:
    """The plain str that the watched library's own calling function holds as ``name``, or None.

    That is the function that made the watched call or the one that called it, both in a module that starts with
    ``package`` (``"httpx."``): the variables of the host's own functions are not read.
    """
    for _ in range(2):  # without ``f_code``, whose reading is an audit event the sensor's hook receives
        if caller is None or type(module := _global(caller.f_globals, "__name__")) is not str:
            return None
        if not module.startswith(package):
            return None
        local: Any = caller.f_locals
        value: object = local.get(name)
        if type(local) is dict and sys.getrefcount(cast("object", local)) <= _UNSHARED:  # as in ``_deliver``
            local.clear()
        if type(value) is str:
            return value
        caller = caller.f_back
    return None


class WatchHub:
    def __init__(self, tools: MonitoringToolAllocator = allocator) -> None:
        self._tools = tools
        self._tool: MonitoringTool | None = None
        self._watchers: dict[int, weakref.ref[Watcher]] = {}  # by id(watcher)
        self._watched: dict[int, _Watched] = {}  # by _identity(code); replaced whole, the callback only reads it
        self._pending: tuple[str, ...] = ()  # modules a watcher waits for
        self._lazy: tuple[str, ...] = ()  # those that are in sys.modules already and have not run
        self._recheck = False  # something changed that only a new look at every watch settles
        # whether another tool handled exceptions at the last look; None when no watched function depends on it
        self._beside: bool | None = None
        self._lock = threading.Lock()

    def hold_during_fork(self) -> None:
        """A child forked during another thread's switch would wait for the lock for ever, so a fork waits."""
        if sys.platform != "win32":
            lock = self._lock
            os.register_at_fork(before=lock.acquire, after_in_parent=lock.release, after_in_child=lock.release)

    def enable(self, watcher: Watcher) -> None:
        with self._lock:
            self._watchers[id(watcher)] = weakref.ref(watcher, self._gone)
            self._sync()

    def disable(self, watcher: Watcher) -> None:
        with self._lock:
            if self._watchers.pop(id(watcher), None) is not None:
                self._sync()

    def refresh(self) -> None:
        """Watch what was imported, freed or switched off since the last look: at the start of a host request.

        shortcut: a function replaced while the host still holds the earlier one is not watched until the next switch;
        its watcher can tell from ``find``. Compare every watched function per request when that is not enough.
        """
        if self._recheck or self._changed():
            self._sync_unless_busy()

    def _changed(self) -> bool:
        if self._beside is not None and self._beside is not self._exceptions_monitored():
            return True
        for name in self._lazy:
            if type(sys.modules.get(name)) is not _LAZY:
                return True
        if sys.modules.keys().isdisjoint(self._pending):  # per request: one call for all the names
            return False
        for name in self._pending:  # noqa: SIM110 - no generator
            if sys.modules.get(name) is not None:  # None is how an import is blocked
                return True
        return False

    def recheck(self) -> None:
        """Ask for a new look at the next ``refresh``; safe inside the callback, where the lock is not taken."""
        self._recheck = True

    def _gone(self, _ref: object, ending: Callable[[], bool] = sys.is_finalizing) -> None:
        """A watcher or a watched code object was freed, on whichever thread ran the collector.

        Nothing is left to watch once the interpreter ends. ``ending`` is a default: this module's names, ``sys``
        included, are None by then."""
        if ending():
            return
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
            self._watched, self._pending, self._lazy = {}, (), ()
            tool, self._tool = self._tool, None
            for ref in self._watchers.values():
                if (watcher := ref()) is not None:
                    watcher.settled(f"watching failed: {type(error).__name__}", ())
            if tool is not None:
                with contextlib.suppress(Exception):  # the first error is the one reported
                    tool.release()

    def _settle(self) -> None:
        self._recheck, self._beside = False, None
        self._watchers = {key: ref for key, ref in self._watchers.items() if ref() is not None}
        wanted: dict[int, tuple[CodeType, _Watched]] = {}
        ready: list[tuple[Watcher, tuple[str, ...], tuple[tuple[int, CodeType], ...]]] = []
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
            ready.append((watcher, waiting, tuple(codes)))
            self._route(wanted, ref, codes)
        # lists first: no generator here, as in ``_changed``
        lazy = [name for name in pending if type(sys.modules.get(name)) is _LAZY]
        waited = [name for name in pending if name not in lazy]
        self._lazy, self._pending = tuple(lazy), tuple(waited)
        taken = bool(wanted) and not self._claimed()
        for watcher, waiting, watched in ready:
            watcher.settled(IDS_TAKEN if taken else None, waiting, () if taken else watched)
        self._arm({} if taken else wanted)

    def _route(
        self,
        wanted: dict[int, tuple[CodeType, _Watched]],
        ref: weakref.ref[Watcher],
        codes: list[tuple[int, CodeType]],
    ) -> None:
        """Add the watcher to what is wanted of each of its functions."""
        for position, code in codes:
            if self._can_stall(code):  # its stand-in follows; the watcher is told of both, to notice a replaced one
                continue
            if (entry := wanted.get(_identity(code))) is None:
                named = frozenset(_parameters(code))
                entry = code, _Watched(weakref.ref(code, self._gone), named, _keywords(code), [])
                wanted[_identity(code)] = entry
            entry[1].routes.append((ref, position))

    def _look(self, watcher: Watcher) -> tuple[list[tuple[int, CodeType]], str | None, tuple[str, ...]]:
        codes: list[tuple[int, CodeType]] = []
        waiting: list[str] = []
        for position, watch in enumerate(watcher.watches):
            found = find(watch)
            if found is None:
                waiting.append(watch.module)
            elif isinstance(found, str):
                return [], found, ()
            elif not self._can_stall(found):
                codes.append((position, found))
            elif (instead := _find_stand_in(watch)) is not None:
                codes += (position, found), (position, instead)
            else:
                return [], f"{watch.name} is a coroutine or a generator, and {_STALL}", ()
        return codes, None, tuple(dict.fromkeys(waiting))

    def _can_stall(self, code: CodeType) -> bool:
        """Whether ``code`` is a coroutine or a generator beside a tool that listens to handled exceptions."""
        if not code.co_flags & _RESUMABLE:
            return False
        if self._beside is None:
            self._beside = self._exceptions_monitored()
        return self._beside

    def _exceptions_monitored(self) -> bool:
        """Whether another tool listens to EXCEPTION_HANDLED: a watched coroutine or generator first entered at the
        recursion limit then stalls CPython 3.12 to 3.14."""
        if (monitoring := self._tools.monitoring) is None:
            return False
        own = None if self._tool is None else self._tool.tool_id
        get_tool = monitoring.get_tool  # per request: looked up once
        try:
            for tool_id in _TOOL_IDS:
                if (
                    get_tool(tool_id) is not None
                    and tool_id != own
                    and monitoring.get_events(tool_id) & monitoring.events.EXCEPTION_HANDLED
                ):
                    return True
        except ValueError:  # a tool left between the two calls: refused now, and looked at again at the next request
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

    def _started(self, code: CodeType, _offset: int) -> None:  # NOSONAR - a call more fails at the recursion limit
        """Hand the call to every watcher of ``code``. An error passes into the host's call unless it is sharpit's own.

        Own is a ``BaseException`` that ends at a ``raise`` in a file of sharpit, and an ``Exception`` whose traceback
        names, after sharpit's last file, only the standard library, which a reader may call.
        shortcut: an ``Exception`` without a frame of the host (thrown in by another thread, or raised by a handler
        that is part of the standard library) is counted as the watcher's; nothing tells them apart.
        """
        watched = self._watched.get(_identity(code))
        if watched is None or BUSY.active or INTERNAL.get():
            return
        failure: BaseException | None = None
        BUSY.active = True
        try:
            for ref, position in watched.routes:
                if (watcher := ref()) is None or (REQUEST.get() is None and watcher.watches[position].requests_only):
                    continue
                while True:  # once, and once more to tell of an error: one watcher's error is its own
                    try:
                        if failure is None:
                            self._deliver(watched, watcher, position, sys._getframe(1))  # pyright: ignore[reportPrivateUsage]
                        else:
                            watcher.failed(failure)
                        break
                    except BaseException as error:
                        # decided without a call to Python code, which would itself raise at the recursion limit
                        trace, last, offset, own, hosts = error.__traceback__, code, 0, False, False
                        while trace is not None:
                            last, offset, trace = trace.tb_frame.f_code, trace.tb_lasti, trace.tb_next
                            name = last.co_filename
                            own = name.startswith(_OWN)
                            hosts = not own and (hosts or not name.startswith(_PYTHON) or "-packages" in name)
                        if hosts if isinstance(error, Exception) else not own or last.co_code[offset] != _RAISE:
                            raise
                        if failure is not None:
                            break
                        failure = error
                        watcher.gaps["errors"] = watcher.gaps.get("errors", 0) + 1  # ``+=`` would call Python code
                failure = None
        finally:
            failure = None  # its traceback holds this frame, and with it the host's
            BUSY.active = False

    @staticmethod
    def _deliver(watched: _Watched, watcher: Watcher, position: int, frame: FrameType) -> None:
        request = REQUEST.get()
        if watcher.spent or (request is not None and request.context_id != watcher.context_id):
            return
        watch, caller = watcher.watches[position], frame.f_back
        if not watch.own_calls and _same_package(caller, watch.module):
            return
        local: Any = None
        try:
            if watch.arguments:
                local = frame.f_locals
            if watch.stand_in is not None and _is_a(
                local.get("self"), library_type(watch.module, watch.stand_in.other)
            ):
                return
            values: list[object] = []
            for argument in watch.arguments:
                if argument.name in watched.parameters:
                    value = _read(argument, local[argument.name])
                else:
                    value = _read_keyword(argument, local[watched.keywords])
                if value is _UNREAD:
                    watcher.unread(caller)
                    break
                values.append(value)
            else:
                watcher.seen(watch, tuple(values), caller, request)
        finally:
            # 3.12 only; what another tool holds as well is left to it
            if type(local) is dict and sys.getrefcount(cast("object", local)) <= _UNSHARED:
                local.clear()


hub = WatchHub()
hub.hold_during_fork()
