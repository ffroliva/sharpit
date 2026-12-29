"""The raw sqlite3 source in the console (spec 0.3.0 §8.4-8.6, hardening rows A1-A6).

Every case is derived: BootUI wraps a JDBC ``DataSource``, so there is no BootUI oracle for a driver swap.
"""

from __future__ import annotations

import gc
import importlib.util
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.pytest_plugin.inprocess import WithoutEarlier

from fastapi import FastAPI
from sharpit import attach_sql_sources, detach_sql_sources, install
from sharpit.engine import sqla, tools
from sharpit.engine.capture.sqltrace import MASK
from sharpit.engine.sources import dispatch, sqlite
from sharpit.fastapi.adapter import SharpitHandle

_HANDLES: list[SharpitHandle] = []
SECRET = "sk_live_" + "a1b2c3d4e5f6a7b8c9d0"


@pytest.fixture(autouse=True)
def _clean_slate() -> Iterator[None]:
    sqla.detach_all()
    yield
    while _HANDLES:
        _HANDLES.pop().uninstall_capture()
    detach_sql_sources()
    sqlite.detach_all(keep_scan=True)
    sqlite3.connect = sqlite3.dbapi2.connect
    dispatch.set_session_sink(None)
    sqla.detach_all()


def _install(**options: Any) -> SharpitHandle:
    handle = install(FastAPI(), **{"enabled": "ON", "show_banner": False, **options})
    _HANDLES.append(handle)
    return handle


def test_console_shows_sqlite3_data_source():
    handle = _install()
    report = tools.sql_trace_report(handle.context)
    assert report["available"] is True
    assert "sqlite3" in report["dataSources"]
    connection = sqlite3.connect(":memory:")
    connection.execute("select 1")
    entries = tools.sql_trace_report(handle.context)["entries"]
    assert [e["sql"] for e in entries] == ["select ?"]
    connection.close()


def test_suspended_sqlite_hook_stops_routing_an_open_connection():
    """Low-footprint: suspending the sqlite-listeners entry alone also silences a connection patched before."""
    handle = _install()
    connection = sqlite3.connect(":memory:")
    hook = next(h for h in handle.context.capture.hooks.hooks() if h.name == "sqlite-listeners")
    hook.suspend()
    connection.execute("select 1")
    assert tools.sql_trace_report(handle.context)["entries"] == []
    hook.resume()
    connection.execute("select 2")
    assert [e["sql"] for e in tools.sql_trace_report(handle.context)["entries"]] == ["select ?"]
    connection.close()


def test_console_shows_early_connections_limitation():
    """A6: a connection opened before capture started is a displayed limit."""
    sqlite.detach_all()
    gc.collect()  # an earlier test's cached scan or dropped connection must not hide ``early`` (``sqlite._references``)
    early = sqlite3.dbapi2.connect(":memory:")
    handle = _install()
    report = tools.sql_trace_report(handle.context)
    assert sqlite.EARLY_CONNECTIONS in report["warnings"]
    early.close()


def test_console_shows_a_connection_opened_between_two_installations():
    """The second installation counts again: the first one's count is older than the connection."""
    sqlite.detach_all()
    gc.collect()  # a connection that goes in between would hide the one that comes (``sqlite._references``)
    first = _install()
    before = sqlite.preexisting_connections()  # another test of this process may still hold one
    first.uninstall_capture()
    early = sqlite3.connect(":memory:")
    second = _install()
    assert sqlite.preexisting_connections() == before + 1
    assert sqlite.EARLY_CONNECTIONS in tools.sql_trace_report(second.context)["warnings"]
    early.close()


REQUEST_VALUES = {"agent_security_sinks_request_values": True}  # without a sensor: no audit hook is added


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[None]]:
    """The scans made. Each finds a connection in the pool of an engine and a closed one, and counts neither."""
    sa = pytest.importorskip("sqlalchemy")
    monkeypatch.setattr(sqlite, "gc", WithoutEarlier())  # those of other tests may go in between
    sqlite.detach_all()
    engine = sa.create_engine("sqlite://")
    engine.connect().close()
    closed = sqlite3.dbapi2.connect(":memory:")
    closed.close()
    made: list[None] = []
    real = sqlite._scan

    def scan() -> tuple[int, bool, list[str]]:
        made.append(None)
        return real()

    monkeypatch.setattr(sqlite, "_scan", scan)
    yield made
    engine.dispose()
    closed.close()


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize(("options", "expected"), [({}, 1), (REQUEST_VALUES, 4)], ids=["off", "request-values"])
def test_only_installations_with_request_values_scan_each_time(
    scans: list[None], options: dict[str, Any], expected: int
):
    """An application installed for each test of a suite, beside an engine on SQLite, pays for one walk."""
    for _ in range(4):
        _install(**options).uninstall_capture()
    assert len(scans) == expected


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize(("options", "expected"), [({}, 1), (REQUEST_VALUES, 4)], ids=["off", "request-values"])
def test_only_an_early_attach_with_request_values_scans_each_time(
    scans: list[None], options: dict[str, Any], expected: int
):
    for _ in range(4):
        attach_sql_sources(enabled="ON", **options)
        detach_sql_sources()
    assert len(scans) == expected


@pytest.mark.needs_sqlalchemy
@pytest.mark.usefixtures("scans")
@pytest.mark.parametrize("beside", [False, True])
def test_an_installation_with_request_values_counts_what_one_without_them_did_not_notice(beside: bool):
    closed = sqlite3.dbapi2.connect(":memory:")
    closed.close()
    _install().uninstall_capture()
    closed.__init__(":memory:")  # open again: the number of references stays as it is
    other = _install()
    not_noticed = sqlite.preexisting_connections()
    if not beside:
        other.uninstall_capture()
    _install(**REQUEST_VALUES)
    noticed = sqlite.preexisting_connections()
    closed.close()
    assert not_noticed == 0
    assert noticed == 1


def test_console_positional_secret_masked_when_capture_on():
    """A4: a vendor token as a positional parameter is masked by its shape."""
    handle = _install(sql_trace_capture_parameters=True)
    connection = sqlite3.connect(":memory:")
    connection.execute("create table t (v text)")
    connection.execute("insert into t values (?)", (SECRET,))
    entries = tools.sql_trace_report(handle.context)["entries"]
    assert entries[0]["parameters"] == [MASK]
    assert SECRET not in str(entries)
    connection.close()


def test_third_party_call_site_shown_no_parameters(tmp_path: Path):
    """A3: another library's sqlite use is visible by call site, with no rows and no parameters."""
    package_dir = tmp_path / "site-packages"
    package_dir.mkdir()
    (package_dir / "cookie_reader.py").write_text("def read(c):\n    return c.execute('select ?', ('x',)).fetchall()\n")
    spec = importlib.util.spec_from_file_location("cookie_reader", package_dir / "cookie_reader.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    handle = _install()
    connection = sqlite3.connect(":memory:")
    module.read(connection)
    entry = tools.sql_trace_report(handle.context)["entries"][0]
    assert entry["callSite"].startswith("test_sqlite_console:test_third_party_call_site_shown")
    assert entry["parameters"] == []
    connection.close()


def test_sqlite3_switch_off_keeps_stdlib():
    _install(sql_trace_sqlite3_enabled=False)
    assert sqlite3.connect is sqlite3.dbapi2.connect
    assert sqlite.is_attached() is False


def test_inactive_install_leaves_stdlib():
    """A2: an inactive install attaches nothing."""
    _install(enabled="OFF")
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_sql_trace_switch_off_keeps_stdlib():
    _install(sql_trace_enabled=False)
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_attach_sql_sources_and_install_share_one_attachment():
    """Spec §8.5: ``attach_sql_sources()`` then ``install()`` is one patch, and the console leaving keeps it."""
    status = attach_sql_sources(enabled="ON")
    assert status.enabled is True
    patched = sqlite3.connect
    assert patched is not sqlite3.dbapi2.connect
    handle = _install()
    assert sqlite3.connect is patched
    handle.uninstall_capture()
    assert sqlite3.connect is patched
    detach_sql_sources()
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_detach_sql_sources_idempotent():
    detach_sql_sources()
    attach_sql_sources(enabled="ON")
    detach_sql_sources()
    detach_sql_sources()
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_session_holder_survives_context_removal():
    """The plugin's attachment outlives an app's lifespan shutdown."""
    assert sqlite.attach("session") is True
    patched = sqlite3.connect
    handle = _install()
    handle.uninstall_capture()
    assert sqlite3.connect is patched
    assert sqlite.is_attached() is True
    sqlite.detach_all()
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_attach_sql_sources_denied_under_prod_profile(monkeypatch: pytest.MonkeyPatch):
    """A1/A2: a production profile keeps sqlite3 stock; ``SHARPIT_ENABLED=ON`` enables it with the warning."""
    monkeypatch.setenv("APP_ENV", "production")
    status = attach_sql_sources()
    assert status.enabled is False
    assert sqlite3.connect is sqlite3.dbapi2.connect
    forced = attach_sql_sources(enabled="ON")
    assert forced.enabled is True
    assert forced.warnings
    assert sqlite3.connect is not sqlite3.dbapi2.connect


def test_attach_sql_sources_respects_both_switches():
    assert attach_sql_sources(enabled="ON", sql_trace_enabled=False).enabled is True
    assert sqlite3.connect is sqlite3.dbapi2.connect
    assert attach_sql_sources(enabled="ON", sql_trace_sqlite3_enabled=False).enabled is True
    assert sqlite3.connect is sqlite3.dbapi2.connect


def test_sqlite3_switch_off_context_ignores_sqlite3_while_other_holder_attached():
    """Review finding 1: a context whose own sqlite3 switch is off records nothing and lists no sqlite3 source."""
    handle = _install(sql_trace_sqlite3_enabled=False)
    sqlite.attach("other-holder")
    connection = sqlite3.connect(":memory:")
    connection.execute("select 1")
    recorder = handle.context.capture.sql_trace
    assert recorder is not None
    assert recorder.report([])["entries"] == []
    assert "sqlite3" not in tools.sql_trace_report(handle.context)["dataSources"]
    connection.close()


def test_panel_available_with_sqlite3_only(monkeypatch: pytest.MonkeyPatch):
    """SQLAlchemy absent, sqlite3 on: SQL Trace is available through the panels API."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(sqla, "unavailable_reason", lambda: "SQLAlchemy is not imported")
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False)
    _HANDLES.append(handle)
    body = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)).get("/sharpit/api/panels").json()
    row = next(p for p in body["panels"] if p["id"] == "sql-trace")
    assert row["available"] is True
    assert row["unavailableReason"] is None
