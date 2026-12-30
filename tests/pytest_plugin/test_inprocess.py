from __future__ import annotations

import socket
import sqlite3
import threading
import time

import pytest
from tests.pytest_plugin.inprocess import SCAN_CACHE, without_driver_modules

from sharpit.engine.sources import sqlite as sqlite_source


def _attached_count() -> int:
    """The count the plugin's attach records, read through the public path."""
    sqlite_source.attach("t")
    try:
        return sqlite_source.preexisting_connections()
    finally:
        sqlite_source.detach("t")


class _Pool:
    """Stands in for a library owner (its module is SQLAlchemy's), whose connections the scan skips."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection


_Pool.__module__ = "sqlalchemy.pool.fake"


def test_a_connection_an_earlier_test_still_holds_is_not_counted_as_opened_before_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = sqlite3.connect(":memory:")  # an earlier test's connection on this worker, still referenced
    try:
        without_driver_modules(monkeypatch)
        assert _attached_count() == 0
    finally:
        held.close()


def test_an_earlier_connection_whose_owner_is_freed_before_the_run_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = sqlite3.connect(":memory:")
    pool = _Pool(held)
    try:
        without_driver_modules(monkeypatch)
        del pool  # the owner goes; the connection, opened before the helper, stays
        assert _attached_count() == 0
    finally:
        held.close()


def test_a_connection_opened_after_the_helper_is_still_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    without_driver_modules(monkeypatch)
    early = sqlite3.connect(":memory:")  # opened before the inner run attaches: a real early connection
    try:
        assert _attached_count() == 1
    finally:
        early.close()


def test_a_fresh_scan_an_earlier_test_cached_is_not_reused_by_the_inner_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_source, "_preexisting", 5)
    monkeypatch.setattr(sqlite_source, "_scanned_at", time.monotonic())
    without_driver_modules(monkeypatch)
    assert _attached_count() == 0


def _cache() -> tuple[object, ...]:
    return tuple(getattr(sqlite_source, name) for name in SCAN_CACHE)


def test_the_inner_runs_scan_does_not_outlive_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("_preexisting", 7), ("_count_failed", True), ("_early", ["m.connect"]), ("_scanned_at", 1.0)):
        monkeypatch.setattr(sqlite_source, name, value)
    before = _cache()
    with pytest.MonkeyPatch.context() as inner:
        without_driver_modules(inner)
        _attached_count()
    assert _cache() == before


def test_a_connection_reusing_a_freed_earlier_connections_address_is_still_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = sqlite3.connect(":memory:")
    without_driver_modules(monkeypatch)
    earlier.close()
    del earlier  # freed at once unless the helper holds it; CPython then reuses its address for the next connection
    early = sqlite3.connect(":memory:")
    try:
        assert _attached_count() == 1
    finally:
        early.close()


def test_a_nested_run_does_not_import_hypothesis(pytester: pytest.Pytester) -> None:
    """Its plugin imports all of it for the summary of a run that drew nothing, a quarter of the child's time."""
    pytester.makeconftest(
        "import sys\ndef pytest_unconfigure():\n    print('imported:', 'hypothesis.configuration' in sys.modules)"
    )
    pytester.makepyfile("def test_x(): pass")
    result = pytester.runpytest_subprocess("-q")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["imported: False"])


def test_the_rerun_server_lets_go_of_a_worker_that_is_gone() -> None:
    """A nested run with workers leaves its reader threads here: one that never ends slows every later test."""
    reruns = pytest.importorskip("pytest_rerunfailures")
    server = reruns.ServerStatusDB()
    connection, worker = socket.socketpair()
    reader = threading.Thread(target=server.run_connection, args=(connection,), daemon=True)
    with server.sock, connection:
        worker.close()
        reader.start()
        reader.join(10)
        assert not reader.is_alive()
