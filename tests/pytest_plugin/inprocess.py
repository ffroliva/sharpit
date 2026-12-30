"""Isolation for tests that run the plugin in this process (``pytester.runpytest_inprocess``)."""

from __future__ import annotations

import contextlib
import gc
import importlib
import sqlite3
import sys
from typing import Any

import pytest

from sharpit.engine.sources import sqlite as sqlite_source
from sharpit.engine.testsession import outcome

# An in-process run drops the modules it was the first to import. SQLAlchemy does not survive a second import in one
# process ("'InternalTraversal' object is not callable"), so it is imported here, before any such run.
with contextlib.suppress(ImportError):  # the no-sqlalchemy CI job
    importlib.import_module("sqlalchemy.orm")

# the cached scan of the sqlite source
SCAN_CACHE = (
    *("_preexisting", "_count_failed", "_early", "_kept", "_left_out", "_used_again", "_out_of_sight", "_scanned_at"),
)


class WithoutEarlier:
    """``gc`` as the attach scan sees it, minus the connections, and what held ``connect``,
    that existed when the helper ran.

    It holds them, so no id is reused by a connection the inner run opens. The suite freezes its memory after the
    collection, which hides nothing but these: the ancestors of the class are given back, whose absence tells the scan
    of a freeze.
    """

    def __init__(self) -> None:
        kinds: list[type[object]] = [sqlite3.Connection]
        for kind in kinds:
            kinds += type.__subclasses__(kind)
        found = gc.get_referrers(*kinds, sqlite3.dbapi2.connect)
        self._earlier = {
            id(o): o
            for o in found
            if issubclass(type(o), sqlite3.Connection)
            or any(ref is sqlite3.dbapi2.connect for ref in gc.get_referents(o))
        }

    def get_referrers(self, *objs: Any) -> list[Any]:
        found = [o for o in gc.get_referrers(*objs) if id(o) not in self._earlier]
        ancestors = sqlite3.Connection.__mro__
        if sqlite3.Connection in objs and not [o for o in found if o is ancestors]:
            found.append(ancestors)
        return found

    def __getattr__(self, name: str) -> Any:
        return getattr(gc, name)


def without_driver_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-process run shares this process's modules: a driver another test imported would add its own reason.

    So would a module holding an early ``sqlite3.connect`` alias (``from sqlite3 import connect``), and a
    connection an earlier test left open (held or awaiting collection): the attach scan ignores every connection
    that exists when this runs, and scans afresh. The cached scan is restored when the test ends.
    """
    for name in SCAN_CACHE:  # undo restores the cached scan
        monkeypatch.setattr(sqlite_source, name, getattr(sqlite_source, name))
    sqlite_source._scanned_at = None  # an earlier test's cached scan would skip the filtered scan
    monkeypatch.setattr(sqlite_source, "gc", WithoutEarlier())
    for module in outcome.DRIVER_DIALECTS:
        monkeypatch.delitem(sys.modules, module, raising=False)
    for alias in sqlite_source.early_aliases():
        monkeypatch.delitem(sys.modules, alias.rpartition(".")[0], raising=False)
