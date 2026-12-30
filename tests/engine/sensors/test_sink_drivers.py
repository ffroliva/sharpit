"""The database drivers an application uses beside SQLAlchemy: counted by who made the call, never by what it says."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from types import CodeType, ModuleType
from typing import Any

import pytest

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.sensors.gaps import REASONS, Gaps
from sharpit.engine.sensors.sinks import drivers
from sharpit.engine.sensors.sinks.checks import GroupSpec
from sharpit.engine.sensors.sinks.watch import WatchHub, find, hub
from sharpit.engine.testsession.outcome import DRIVER_DIALECTS

CONTEXT = "context"
SPEC = drivers._driver("newdriver", "newdriver.core", "Connection._execute")


def _module(monkeypatch: pytest.MonkeyPatch, name: str, source: str) -> ModuleType:
    module = ModuleType(name)
    exec(source, module.__dict__)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _module(
        monkeypatch,
        "newdriver.core",
        """
class Connection:
    def execute(self, sql):
        return self._execute(sql)
    def _execute(self, sql):
        return sql
""",
    )


@pytest.fixture
def group(driver: ModuleType) -> Iterator[drivers.DriverGroup]:
    del driver
    made = drivers.DriverGroup(SPEC, CONTEXT, None, Gaps())  # type: ignore[arg-type]
    hub.enable(made)
    yield made
    hub.disable(made)


def _call(function: Callable[[], object], *, context: str | None = CONTEXT) -> None:
    token = REQUEST.set(None if context is None else RequestInfo("0" * 16, context, "GET", "/", None, 0, None))
    try:
        function()
    finally:
        REQUEST.reset(token)


def test_a_statement_the_application_sends_itself_is_unrecorded(driver: ModuleType, group: drivers.DriverGroup) -> None:
    assert group.gaps == {}
    _call(lambda: driver.Connection().execute("SELECT 1"))
    assert group.gaps == {"newdriver": 1}


@pytest.mark.parametrize("context", [None, "another"], ids=["no request", "another application's request"])
def test_a_statement_outside_a_request_of_the_application_does_not_count(
    driver: ModuleType, group: drivers.DriverGroup, context: str | None
) -> None:
    _call(lambda: driver.Connection().execute("SELECT 1"), context=context)
    assert group.gaps == {}


@pytest.mark.parametrize("caller", ["sqlalchemy.engine.default", "sqlalchemy.dialects.new"])
def test_a_statement_sqlalchemy_sends_is_recorded(
    driver: ModuleType, group: drivers.DriverGroup, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    dialect = _module(monkeypatch, caller, "def do_execute(cursor, sql): return cursor.execute(sql)")
    _call(lambda: dialect.do_execute(driver.Connection(), "SELECT 1"))
    assert group.gaps == {}


def test_a_listener_that_prepares_a_new_connection_is_sqlalchemys(
    driver: ModuleType, group: drivers.DriverGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _module(monkeypatch, "sqlalchemy.pool.new", "def connect(listener): return listener()")
    _call(lambda: pool.connect(lambda: driver.Connection().execute("SET search_path TO clinic")))
    assert group.gaps == {}


def test_the_same_caller_outside_a_pool_is_the_applications(
    driver: ModuleType, group: drivers.DriverGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = _module(monkeypatch, "sqlalchemy.util.new", "def run(work): return work()")
    _call(lambda: helper.run(lambda: driver.Connection().execute("SELECT 1")))
    assert group.gaps == {"newdriver": 1}


@pytest.mark.parametrize("spec", [SPEC, drivers._driver("newdriver", "newdriver.core", "Connection.renamed")])
def test_a_loaded_driver_that_cannot_be_watched_is_unrecorded(driver: ModuleType, spec: GroupSpec) -> None:
    del driver
    watched = WatchHub()
    made = drivers.DriverGroup(spec, CONTEXT, None, Gaps(), watched)  # type: ignore[arg-type]
    watched.enable(made)
    found = "newdriver" in made.gaps
    watched.disable(made)
    assert found is (spec is not SPEC)


def test_a_driver_that_is_not_loaded_is_no_gap() -> None:
    made = drivers.DriverGroup(SPEC, CONTEXT, None, Gaps())  # type: ignore[arg-type]
    made.settled("not found", ())
    assert made.gaps == {}


def test_every_driver_of_the_closed_list_is_known() -> None:
    assert DRIVER_DIALECTS.keys() <= REASONS.keys()


@pytest.mark.parametrize("name", ["aiosqlite", "psycopg", "pymysql"])
def test_the_watched_functions_exist_in_the_installed_driver(name: str) -> None:
    pytest.importorskip(name)
    if name == "aiosqlite":
        pytest.importorskip("aiosqlite.core")
    (spec,) = [spec for spec in drivers.DRIVERS if spec.id == name]
    codes: list[Any] = [find(watch) for watch in spec.watches]
    assert {type(code) for code in codes} == {CodeType}
