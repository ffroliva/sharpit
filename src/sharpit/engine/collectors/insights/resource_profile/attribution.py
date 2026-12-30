"""One reading of the stacks of the host's threads, and the request each stack that is not waiting works for.

A sample is attributed only on evidence, never on a guess: the event loop's current task whose coroutine is on the
stack, or the context an AnyIO worker runs its function in. Everything else counts as outside requests. The stacks are
those of running threads, so a second reading confirms each sample: its innermost frame was on the stack all the time.

Only code names leave a frame: module, function, line and the base name of the file. No frame is kept after a reading,
since a frame keeps the host's objects alive. One local variable is read, ``context`` of AnyIO's ``WorkerThread``:
the context of a function that runs on a worker thread is reachable from another thread in no other way.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from types import CodeType, FrameType
from typing import Any

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.frames import is_application_frame

MAX_REQUESTS = 10_000  # JfrProfiler.MAX_REQUESTS
MAX_FRAMES_PER_REQUEST = 64  # JfrProfiler.MAX_FRAMES_PER_REQUEST
MAX_FRAMES = 50_000  # of all requests together: ten minutes of distinct frames stay within some 20 MB
MAX_DEPTH = 1_000  # Python's default recursion limit; what lies deeper is not read
MAX_NAME = 200
WORKER_LOCAL = "context"

# (module, qualified name) of the innermost Python frame of a thread that waits; what it waits in is C, with no frame.
# The list of the Threads panel, and the runner of an event loop without Python frames (uvloop).
WAITS = frozenset(
    {
        ("threading", "Condition.wait"),
        ("threading", "Thread.join"),
        ("threading", "Thread._wait_for_tstate_lock"),
        ("selectors", "SelectSelector._select"),
        ("selectors", "SelectSelector.select"),
        ("selectors", "PollSelector.select"),
        ("selectors", "EpollSelector.select"),
        ("selectors", "DevpollSelector.select"),
        ("selectors", "KqueueSelector.select"),
        ("asyncio.windows_events", "IocpProactor._poll"),
        ("asyncio.runners", "Runner.run"),
        ("concurrent.futures.thread", "_worker"),
    }
)
_THREAD_MODULES = frozenset({"threading", "concurrent"})  # below them is what the thread was started for

_item = dict[str, Any].get  # not the globals' own: ``exec`` accepts a subclass, whose method is the host's code

Label = tuple[str, str, int, str]  # module, function, line, base name of the file


@dataclass(slots=True)
class RequestSamples:
    samples: int = 0
    frames: dict[Label, int] = field(default_factory=dict[Label, int])


def _text(name: object) -> str:
    """A name as it is, if it is plain text: a module can call itself any object of the host."""
    return name if type(name) is str and len(name) <= MAX_NAME else "?"


def _module(frame: FrameType) -> str:
    return _text(_item(frame.f_globals, "__name__"))


def _label(frame: FrameType) -> Label:
    code = frame.f_code
    return _module(frame), _text(code.co_qualname), frame.f_lineno or 0, _text(os.path.basename(code.co_filename))


def waits(frame: FrameType) -> bool:
    """Whether the thread whose innermost frame this is waits in the standard library."""
    return (_module(frame), frame.f_code.co_qualname) in WAITS


def _stack(frame: FrameType | None) -> list[FrameType]:
    """The frames from the innermost outwards."""
    stack: list[FrameType] = []
    while frame is not None and len(stack) < MAX_DEPTH:
        stack.append(frame)
        frame = frame.f_back
    return stack


def _is_sharpits_own(stack: list[FrameType]) -> bool:
    """Whether sharpit started the thread: the first function that is not the thread machinery's is sharpit's."""
    started = next((m for f in reversed(stack) if (m := _module(f)).partition(".")[0] not in _THREAD_MODULES), "")
    return started.partition(".")[0] == "sharpit"


def _application_label(stack: list[FrameType]) -> Label:
    """``JfrProfiler.Jfr.frame``: the first application frame, or the innermost frame when there is none."""
    return _label(next((f for f in stack if is_application_frame(f.f_code.co_filename)), stack[0]))


def _worker_code() -> CodeType | None:
    """The code of AnyIO's worker thread that runs a request's function, once the host has loaded it: ``_run_job``
    since AnyIO 4.17, ``run`` before."""
    worker = getattr(sys.modules.get("anyio._backends._asyncio"), "WorkerThread", None)
    code = getattr(getattr(worker, "_run_job", getattr(worker, "run", None)), "__code__", None)
    return code if isinstance(code, CodeType) else None


@functools.cache
def _variable_reader() -> Callable[[FrameType, str], object] | None:
    """``PyFrame_GetVar``, for Python 3.12: ``f_locals`` there copies every local variable into a dictionary that the
    frame keeps, so an idle worker would hold the arguments of its last request."""
    try:
        import ctypes  # noqa: PLC0415 - only Python 3.12 needs it

        read = ctypes.pythonapi.PyFrame_GetVar
        read.restype = ctypes.py_object
        read.argtypes = [ctypes.py_object, ctypes.py_object]
    except (ImportError, AttributeError):
        return None
    return read


def _worker_context(frame: FrameType) -> object:
    """The context an AnyIO worker runs its function in; None between two functions."""
    if sys.version_info >= (3, 13):
        return frame.f_locals.get(WORKER_LOCAL)
    read = _variable_reader()
    try:
        return None if read is None else read(frame, WORKER_LOCAL)
    except NameError:
        return None


def _request_of(context: object) -> RequestInfo | None:
    info = context.get(REQUEST) if isinstance(context, contextvars.Context) else None
    return info if isinstance(info, RequestInfo) else None


def _current_task(loop: asyncio.AbstractEventLoop | None) -> tuple[FrameType | None, RequestInfo | None]:
    """The outermost frame of the task ``loop`` runs now, and the task's request."""
    task: Any = None if loop is None else asyncio.current_task(loop)
    if not isinstance(task, asyncio.Task):
        return None, None
    running: Any = task  # pyright: ignore[reportUnknownVariableType] - the result type is the host's
    root = getattr(running.get_coro(), "cr_frame", None)
    return (None, None) if root is None else (root, _request_of(running.get_context()))


class StackSamples:
    """The samples of one session, for the application ``context_id``."""

    def __init__(
        self, context_id: str, loop: Callable[[], asyncio.AbstractEventLoop | None], *, frames: bool = True
    ) -> None:
        self.context_id = context_id
        self.samples = 0  # of every thread that was not waiting, sharpit's own left out
        self.outside = 0
        self.requests: dict[str, RequestSamples] = {}
        self.requests_truncated = False
        self.frames_truncated = False
        self._loop = loop
        self._frames = frames  # False: the exposure hides them, so none is read
        self._kept = 0
        self._labels: dict[Label, Label] = {}  # one object per distinct frame, however many requests ran it

    def tick(self) -> None:
        """Take one sample of each thread that is not waiting."""
        stacks = sys._current_frames()  # pyright: ignore[reportPrivateUsage]
        again: dict[int, FrameType] = {}
        root: FrameType | None = None
        found: list[tuple[int, RequestInfo | None, Label | None]] = []
        try:
            del stacks[threading.get_ident()]  # this frame: the dictionary and it would keep each other alive
            root, info = _current_task(self._loop())
            for ident, innermost in stacks.items():
                if not waits(innermost):
                    self._read(ident, innermost, root, info, found)
            again = sys._current_frames()  # pyright: ignore[reportPrivateUsage]
            for ident, request, label in found:
                still = request is not None and not request.call_returned and stacks[ident] in _stack(again.get(ident))
                self.add(request.id if request is not None and still else None, label)
        finally:
            stacks.clear()
            again.clear()

    def _read(
        self,
        ident: int,
        innermost: FrameType,
        root: FrameType | None,
        info: RequestInfo | None,
        found: list[tuple[int, RequestInfo | None, Label | None]],
    ) -> None:
        stack = _stack(innermost)
        if _is_sharpits_own(stack):
            return
        worker = _worker_code()
        for frame in stack:
            if frame is root:
                break
            if frame.f_code is worker:
                info = _request_of(_worker_context(frame))
                break
        else:
            info = None
        # a request of another application is not this one's, and what runs on after a request is no longer its work
        own = info is not None and info.context_id == self.context_id and not info.call_returned
        label = _application_label(stack) if self._frames else None
        found.append((ident, info if own else None, label))

    def add(self, request_id: str | None, label: Label | None) -> None:
        """Count one sample (``JfrProfiler.Jfr.analyze``)."""
        self.samples += 1
        if request_id is None:
            self.outside += 1
            return
        kept = self.requests.get(request_id)
        if kept is None:
            if len(self.requests) >= MAX_REQUESTS:
                self.requests_truncated = True
                return
            kept = self.requests[request_id] = RequestSamples()
        kept.samples += 1
        if label is None:
            return
        if label not in kept.frames:
            if len(kept.frames) >= MAX_FRAMES_PER_REQUEST:
                return
            if self._kept >= MAX_FRAMES:
                self.frames_truncated = True
                return
            self._kept += 1
            label = self._labels.setdefault(label, label)
        kept.frames[label] = kept.frames.get(label, 0) + 1
