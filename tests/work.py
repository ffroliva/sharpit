"""A count of the work a call does, which no load of the machine changes."""

from __future__ import annotations

import sys
from collections.abc import Callable
from types import FrameType
from typing import Any


class _WorkLimit(BaseException):
    """Not an ``Exception``: nothing under test may swallow it."""


def lines_executed(call: Callable[[], object], limit: int) -> int:
    """The lines of Python that ``call`` runs, a count that no load changes. It stops past ``limit``."""
    lines = 0

    def trace(_frame: FrameType, event: str, _arg: object) -> Callable[..., Any]:
        nonlocal lines
        if event == "line":
            lines += 1
            if lines > limit:
                raise _WorkLimit
        return trace

    outer = sys.gettrace()
    sys.settrace(trace)
    try:
        call()
    except _WorkLimit:
        pass
    finally:
        sys.settrace(outer)
    return lines
