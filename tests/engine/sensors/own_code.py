"""Readers written in a test, which the watch must take for sharpit's own code, as every reader of a check is."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import sharpit

OWN_FILE = os.path.join(os.path.dirname(sharpit.__file__), "engine", "sensors", "sinks", "reader.py")


def as_own[Made: Callable[..., Any]](function: Made) -> Made:
    """``function`` with its code moved into one of sharpit's files."""
    function.__code__ = function.__code__.replace(co_filename=OWN_FILE)
    return function
