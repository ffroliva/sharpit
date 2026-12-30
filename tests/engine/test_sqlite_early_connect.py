"""A ``sqlite3.connect`` that something kept from before the capture opens connections that are not traced: it is told.

Every case is derived: BootUI wraps a JDBC ``DataSource``, so there is no BootUI oracle for a kept driver function.
"""

from __future__ import annotations

import functools
import importlib.util
import sqlite3
import sys
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.pytest_plugin.inprocess import WithoutEarlier

from sharpit.engine.sources import sqlite

HOLDER = "test"


@pytest.fixture(autouse=True)
def _fresh_scan(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each attach scans, and the scan sees nothing of an earlier test."""
    monkeypatch.setattr(sqlite, "gc", WithoutEarlier())
    for alias in sqlite.early_aliases():
        monkeypatch.delitem(sys.modules, alias.rpartition(".")[0], raising=False)
    sqlite.detach_all()
    yield
    sqlite.detach_all()


def _class_attribute(connect: Any) -> Any:
    return type("Settings", (), {"connect": connect})


def _instance_attribute(connect: Any) -> Any:
    return types.SimpleNamespace(connect=connect)


def _default(connect: Any) -> Any:
    def opened(connect: Any = connect) -> Any:
        return connect(":memory:")

    return opened


def _closure(connect: Any) -> Any:
    return lambda: connect(":memory:")


KEPT: dict[str, Callable[[Any], Any]] = {
    "partial": lambda connect: functools.partial(connect, ":memory:"),
    "class attribute": _class_attribute,
    "instance attribute": _instance_attribute,
    "dict entry": lambda connect: {"sqlite": connect},
    "list": lambda connect: [connect],
    "default of a parameter": _default,
    "closure": _closure,
    "module that is not imported": lambda connect: vars(types.ModuleType("gone")) | {"connect": connect},
}


@pytest.mark.parametrize("name", list(KEPT))
def test_a_connect_that_an_object_keeps_from_before_is_a_limitation(name: str):
    kept = KEPT[name](sqlite3.connect)
    sqlite.attach(HOLDER)
    assert sqlite.limitations() == [sqlite.EARLY_CONNECTIONS]
    assert sqlite.early_aliases() == []
    del kept


def test_a_kept_connect_is_told_again_when_the_scan_is_used_again():
    kept = functools.partial(sqlite3.connect, ":memory:")
    for _ in range(2):
        sqlite.attach(HOLDER)
        told = sqlite.limitations()
        sqlite.detach(HOLDER)
        assert told == [sqlite.EARLY_CONNECTIONS]
    del kept
    sqlite.attach(HOLDER)
    assert sqlite.limitations() == []


def test_the_tracing_function_that_a_module_kept_is_no_limitation():
    """It traces again as soon as the source is attached, whoever keeps it."""
    sqlite.attach(HOLDER)
    kept = [functools.partial(sqlite3.connect, ":memory:")]
    sqlite.detach_all()
    sqlite.attach(HOLDER)
    assert type(kept[0]()) is sqlite.TracedConnection
    assert sqlite.limitations() == []


def test_a_function_that_looks_connect_up_when_it_is_called_is_no_limitation():
    """The usual ``creator`` of an engine."""
    opened = [lambda: sqlite3.connect(":memory:")]
    sqlite.attach(HOLDER)
    assert type(opened[0]()) is sqlite.TracedConnection
    assert sqlite.limitations() == []


def _closing_over(real: Any) -> Any:
    @functools.wraps(real)
    def connect(*args: Any, **kwargs: Any) -> Any:
        return real(*args, **kwargs)

    return connect


def _replace_connect(monkeypatch: pytest.MonkeyPatch, wrap: Callable[[Any], Any]) -> None:
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", None)
    # Snapshot after monkeypatch stores the original for undo, before creating the wrapper under test.
    monkeypatch.setattr(sqlite, "gc", WithoutEarlier())
    monkeypatch.setattr(sqlite3, "connect", wrap(real))


def test_a_library_that_replaced_connect_before_keeps_it_and_is_no_limitation(monkeypatch: pytest.MonkeyPatch):
    """What it opens comes through the tracing function first, which hands it the traced class."""
    _replace_connect(monkeypatch, _closing_over)
    sqlite.attach(HOLDER)
    assert type(sqlite3.connect(":memory:")) is sqlite.TracedConnection
    assert sqlite.limitations() == []


def _lazy(name: str, folder: Path) -> types.ModuleType:
    path = folder / f"{name}.py"
    path.write_text("LOADED = True\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    spec.loader = importlib.util.LazyLoader(spec.loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_scan_does_not_load_a_lazy_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _lazy("a_lazy_module", tmp_path)
    monkeypatch.setitem(sys.modules, "a_lazy_module", module)
    sqlite.attach(HOLDER)
    assert "LOADED" not in object.__getattribute__(module, "__dict__")


def test_an_entry_without_a_namespace_is_no_error_of_the_scan(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "blocked_module", None)
    monkeypatch.setitem(sys.modules, "odd_module", object())  # type: ignore[arg-type]
    sqlite.attach(HOLDER)
    assert sqlite.limitations() == []


def test_an_error_while_the_modules_are_read_is_a_limitation(monkeypatch: pytest.MonkeyPatch):
    def broken() -> list[str]:
        raise RuntimeError("a module raised")

    monkeypatch.setattr(sqlite, "early_aliases", broken)
    sqlite.attach(HOLDER)
    assert sqlite.limitations() == [sqlite.COUNT_FAILED]
