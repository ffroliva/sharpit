"""Which stack frames are the host application's own code (spec §7.2): a file-path rule, cached per file name."""

from __future__ import annotations

import functools
import os
import sys
import sysconfig
from types import FrameType
from typing import Any

_STDLIB = tuple(
    dict.fromkeys(  # ordered de-duplication: stdlib and platstdlib are often the same directory
        os.path.normcase(os.path.abspath(p)) + os.sep
        for k in ("stdlib", "platstdlib")
        if (p := sysconfig.get_paths().get(k))
    )
)
_SHARPIT = os.path.normcase(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))) + os.sep  # sharpit/
_PACKAGE_DIRS = {"site-packages", "dist-packages"}
_HAND_OVER = frozenset(
    directory + os.path.normcase(name)
    for directory in _STDLIB
    for name in ("functools.py", "threading.py", "concurrent/futures/thread.py", "multiprocessing/pool.py")
)
# where the standard library compiles a source it wrote or a type annotation, under the file name ``<string>``
_CODE_GENERATORS = frozenset(
    directory + os.path.normcase(name)
    for directory in _STDLIB
    for name in (
        "dataclasses.py",
        "collections/__init__.py",
        "typing.py",
        "annotationlib.py",  # 3.14
        "inspect.py",
        "gettext.py",
        "multiprocessing/managers.py",
        "multiprocessing/sharedctypes.py",
    )
)
_ASYNCIO = tuple(directory + "asyncio" + os.sep for directory in _STDLIB)
# where asyncio runs a callback or a task, and where a loop without Python frames (uvloop) is run from
_EVENT_LOOP = frozenset(directory + name for directory in _ASYNCIO for name in ("events.py", "runners.py"))


@functools.lru_cache(maxsize=4096)
def is_application_frame(filename: str) -> bool:
    """False for installed packages, the standard library, sharpit itself and synthetic files (``<frozen ...>``)."""
    if not filename or filename.startswith("<"):
        return False
    path = os.path.normcase(os.path.abspath(filename))
    if _PACKAGE_DIRS & set(path.split(os.sep)):
        return False
    return not path.startswith((*_STDLIB, _SHARPIT))


@functools.lru_cache(maxsize=4096)
def is_runtime_frame(filename: str) -> bool:
    """True for the standard library's own code and sharpit's, never for an installed package's."""
    if filename.startswith("<"):
        return filename.startswith("<frozen ")
    path = os.path.normcase(os.path.abspath(filename))
    if path.startswith(_SHARPIT):
        return True
    return path.startswith(_STDLIB) and not _PACKAGE_DIRS & set(path.split(os.sep))


@functools.lru_cache(maxsize=4096)
def is_code_generator_frame(filename: str) -> bool:
    """True for the standard-library modules that compile what they wrote: the application evaluates nothing there."""
    return os.path.normcase(os.path.abspath(filename)) in _CODE_GENERATORS


@functools.lru_cache(maxsize=4096)
def is_hand_over_frame(filename: str) -> bool:
    """True for the standard-library modules, and anyio, that call what they were handed: a frame there did not choose
    the call."""
    path = os.path.normcase(os.path.abspath(filename))
    if path in _HAND_OVER or path.startswith(_ASYNCIO):
        return True
    return any(f"{os.sep}{directory}{os.sep}anyio{os.sep}" in path for directory in _PACKAGE_DIRS)


@functools.lru_cache(maxsize=4096)
def is_event_loop_frame(filename: str) -> bool:
    """True where the event loop calls a task or a callback: the frames above it run the loop, and asked for nothing."""
    return os.path.normcase(os.path.abspath(filename)) in _EVENT_LOOP


def _greenlet_parent() -> Any:
    """The current greenlet's parent, or None when greenlet is not loaded or the current greenlet has none."""
    greenlet_module = sys.modules.get("greenlet")
    if greenlet_module is None:
        return None
    return getattr(greenlet_module.getcurrent(), "parent", None)


def first_application_frame(frame: FrameType | None, limit: int = 64) -> FrameType | None:
    """The first application frame, walking f_back and then the greenlet parent's gr_frame chain;
    keeps no frame reference after return."""
    current = frame
    parent: Any = None
    greenlet_checked = False
    passed = None  # the file of the last frame passed over: the frames of one library call mostly share it
    try:
        for _ in range(limit):
            if current is None:
                if not greenlet_checked:
                    parent = _greenlet_parent()
                    greenlet_checked = True
                if parent is None:
                    return None
                current, parent = parent.gr_frame, getattr(parent, "parent", None)
                if current is None:
                    return None
            filename = current.f_code.co_filename
            if filename is not passed:
                if is_application_frame(filename):
                    return current
                passed = filename
            current = current.f_back
        return None
    finally:
        current = None
        parent = None


def call_site_label(frame: FrameType) -> str:
    """A call site formatted as ``module:qualname``, without a line number."""
    return f"{frame.f_globals.get('__name__', '?')}:{frame.f_code.co_qualname}"
