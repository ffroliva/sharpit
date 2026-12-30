"""Whose exception it is: sharpit's own never leaves the watch's callback, the application's always does.

The readers are compiled as one of sharpit's own files, as every reader of a check is.
"""

from __future__ import annotations

import ctypes
import gc
import ipaddress
import json
import os
import signal
import sys
import threading
import time
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from types import FrameType, ModuleType
from typing import Any

import pytest
from tests.engine.sensors.own_code import OWN_FILE, as_own

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.sensors.allocator import TOOL_IDS, MonitoringToolAllocator
from sharpit.engine.sensors.audit import BUSY
from sharpit.engine.sensors.sinks.watch import Argument, Watch, WatchHub

LIBRARY = "sharpit_test_errors"
SPARE = range(24)  # calls left to the recursion limit, past what the callback, a reader and a handler need


class Stopped(BaseException):
    """A thread-kill timeout that no ``except Exception`` of the application may stop."""


class Recorder:
    context_id, spent = "app", False

    def __init__(self, reader: Callable[..., Any]) -> None:
        self.watches = (Watch(LIBRARY, "new", reader, (Argument("name"),)),)
        self.values: list[Any] = []
        self.errors: list[str] = []
        self.gaps = Counter[str]()

    def settled(self, reason: str | None, _waiting: object, _codes: object = ()) -> None:
        assert reason is None

    @as_own
    def seen(
        self, watch: Watch, values: tuple[Any, ...], _caller: FrameType | None, _request: RequestInfo | None
    ) -> None:
        self.values.append(watch.read(*values))

    def unread(self, _caller: FrameType | None) -> None:
        self.errors.append("unread")

    @as_own
    def failed(self, error: BaseException) -> None:
        self.errors.append(type(error).__name__)


@pytest.fixture
def hub() -> Iterator[WatchHub]:
    if [sys.monitoring.get_tool(i) for i in TOOL_IDS] != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    made = WatchHub(MonitoringToolAllocator())
    yield made
    for ref in list(made._watchers.values()):
        if (watcher := ref()) is not None:
            made.disable(watcher)


@pytest.fixture
def library() -> Iterator[ModuleType]:
    module = ModuleType(LIBRARY)
    exec("def new(name):\n    return name\n", module.__dict__)
    sys.modules[LIBRARY] = module
    yield module
    sys.modules.pop(LIBRARY, None)


def own(statement: str, **names: Any) -> Callable[..., Any]:
    """A function whose code is one of sharpit's own files."""
    # ``endless`` takes no ``*args``: CPython 3.13 never stops a function that has them at the recursion limit
    source = f"def endless():\n    endless()\n\ndef read(*_values):\n    {statement}\n"
    exec(compile(source, OWN_FILE, "exec"), names)
    return names["read"]


def outcome(call: Callable[..., Any], *args: Any) -> str:
    """What the application sees of a watched call."""
    try:
        return str(call(*args))
    except BaseException as error:
        return type(error).__name__


def throw(kind: type[BaseException], before: Callable[[int], None] = id) -> Callable[..., Any]:
    """A reader during which another thread throws ``kind`` into this one, as a thread-kill timeout does."""
    ident, thrown = ctypes.c_ulong(threading.get_ident()), ctypes.py_object(kind)
    return own(
        "before(0); send(ident, kind)",
        before=before,
        send=ctypes.pythonapi.PyThreadState_SetAsyncExc,
        ident=ident,
        kind=thrown,
    )


# ---- sharpit's own ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "counted"),
    [
        ("raise SystemExit", ["SystemExit"]),
        ("raise KeyboardInterrupt", ["KeyboardInterrupt"]),
        ("raise ValueError", ["ValueError"]),
        ("1 / 0", ["ZeroDivisionError"]),
        ("parse('x')", ["ValueError"]),
        ("raise RecursionError", ["RecursionError"]),
        ("endless()", ["RecursionError"]),
    ],
    ids=["exit", "interrupt", "error", "operator", "python-library", "recursion-error", "endless"],
)
def test_what_a_reader_raises_never_reaches_the_host(
    hub: WatchHub, library: ModuleType, statement: str, counted: list[str]
) -> None:
    recorder = Recorder(own(statement, parse=ipaddress.ip_address))
    hub.enable(recorder)
    assert outcome(library.new, "md5") == "md5"
    assert recorder.errors == counted


def test_a_watcher_that_cannot_count_its_error_never_reaches_the_host(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(own("1 / 0"))
    recorder.failed = own("raise RuntimeError")  # type: ignore[method-assign]
    hub.enable(recorder)
    assert outcome(library.new, "md5") == "md5"


# ---- the application's ------------------------------------------------------------------------------------------


def _interrupt(*_signal: object) -> None:
    raise KeyboardInterrupt


def _stop(*_signal: object) -> None:
    raise SystemExit(3)


def _late(*_signal: object) -> None:
    raise TimeoutError


def _late_in_a_package(*_signal: object) -> None:
    raise TimeoutError


_late_in_a_package.__code__ = _late_in_a_package.__code__.replace(
    co_filename=os.path.join(os.path.dirname(os.__file__), "site-packages", "worker", "timeouts.py")
)


def _late_in_the_library(*_signal: object) -> None:
    json.loads("{")


@pytest.mark.parametrize(
    ("handler", "raised"),
    [
        (signal.default_int_handler, "KeyboardInterrupt"),
        (_interrupt, "KeyboardInterrupt"),
        (_stop, "SystemExit"),
        (_late, "TimeoutError"),
        (_late_in_the_library, "JSONDecodeError"),
        (_late_in_a_package, "TimeoutError"),
    ],
    ids=["ctrl-c", "interrupt", "exit", "timeout", "python-library", "package"],
)
def test_what_a_signal_handler_raises_reaches_the_host(
    hub: WatchHub, library: ModuleType, handler: Any, raised: str
) -> None:
    recorder = Recorder(own("send(signal)", send=signal.raise_signal, signal=signal.SIGINT))
    hub.enable(recorder)
    before = signal.signal(signal.SIGINT, handler)
    try:
        escaped = outcome(library.new, "md5")
    finally:
        signal.signal(signal.SIGINT, before)
    assert escaped == raised
    assert BUSY.active is False
    assert recorder.errors == []


def test_an_interrupt_while_an_error_is_counted_reaches_the_host_and_keeps_no_argument(
    hub: WatchHub, library: ModuleType
) -> None:
    recorder = Recorder(own("pass"))
    recorder.unread = own("1 / 0")  # type: ignore[method-assign]
    recorder.failed = own("send(signal)", send=signal.raise_signal, signal=signal.SIGINT)  # type: ignore[method-assign]
    hub.enable(recorder)
    value = type("Value", (), {})()
    freed = weakref.ref(value)
    before = signal.signal(signal.SIGINT, signal.default_int_handler)  # a background shell run ignores it
    gc.disable()
    try:
        escaped = outcome(library.new, value)
        del value
        assert freed() is None
    finally:
        gc.enable()
        signal.signal(signal.SIGINT, before)
    assert escaped == "KeyboardInterrupt"


@pytest.mark.skipif(sys.platform == "win32", reason="no interval timer on Windows")
@pytest.mark.parametrize(("handler", "raised"), [(_late, "TimeoutError"), (_stop, "SystemExit")])
def test_a_one_shot_alarm_is_never_lost(hub: WatchHub, library: ModuleType, handler: Any, raised: str) -> None:
    recorder = Recorder(own("while clock() < end: pass", clock=time.monotonic, end=time.monotonic() + 5))
    hub.enable(recorder)
    before = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    try:
        escaped = outcome(library.new, "md5")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    assert escaped == raised
    assert recorder.errors == []


@pytest.mark.parametrize("kind", [SystemExit, KeyboardInterrupt, Stopped])
def test_an_exit_thrown_in_by_another_thread_reaches_the_host(
    hub: WatchHub, library: ModuleType, kind: type[BaseException]
) -> None:
    recorder = Recorder(throw(kind))
    hub.enable(recorder)
    assert outcome(library.new, "md5") == kind.__name__
    assert BUSY.active is False
    assert recorder.errors == []


def test_an_ordinary_exception_thrown_in_by_another_thread_is_counted(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(throw(TimeoutError))  # no frame of its own: nothing tells it from the reader's
    hub.enable(recorder)
    assert outcome(library.new, "md5") == "md5"
    assert recorder.errors == ["TimeoutError"]


# ---- at the recursion limit -------------------------------------------------------------------------------------


def _descend(depth: int, call: Callable[..., Any]) -> Any:
    return call("md5") if depth == 0 else _descend(depth - 1, call)


def _near_the_limit(call: Callable[..., Any]) -> list[str]:
    """The outcome of ``call`` with 0, 1, 2, ... frames to spare."""
    used, frame = 0, sys._getframe()
    while frame is not None:
        used, frame = used + 1, frame.f_back
    return [outcome(_descend, sys.getrecursionlimit() - used - spare, call) for spare in SPARE]


@pytest.mark.parametrize("statement", ["pass", "1 / 0", "raise SystemExit", "parse('x')"])
def test_a_reader_at_the_recursion_limit_costs_the_host_the_callbacks_own_frame_only(
    hub: WatchHub, library: ModuleType, statement: str
) -> None:
    alone = _near_the_limit(library.new)
    recorder = Recorder(own(statement, parse=ipaddress.ip_address))
    hub.enable(recorder)
    watched = _near_the_limit(library.new)
    assert set(watched) == {"RecursionError", "md5"}
    assert recorder.values or recorder.errors
    assert watched.count("RecursionError") <= alone.count("RecursionError") + 1


def test_an_exit_thrown_in_at_the_recursion_limit_reaches_the_host(hub: WatchHub, library: ModuleType) -> None:
    entered: list[int] = []
    recorder = Recorder(throw(SystemExit, entered.append))
    hub.enable(recorder)
    outcomes = _near_the_limit(library.new)
    assert "SystemExit" not in recorder.errors
    assert 0 < len(entered) < len(SPARE)
    assert outcomes.count("SystemExit") == len(entered)
