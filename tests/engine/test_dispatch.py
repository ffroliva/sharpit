"""The shared SQL event path (spec 0.3.0 §8.1): routing to console contexts, the session sink, failure isolation.

Every case is derived: the routing rules moved out of ``sqla`` unchanged (they had no BootUI oracle).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, TEST, RequestInfo  # noqa: E402
from sharpit.engine.capture.frames import is_application_frame  # noqa: E402
from sharpit.engine.capture.sqltrace import MAX_CALL_SITE_FRAMES  # noqa: E402
from sharpit.engine.sources import dispatch  # noqa: E402
from sharpit.engine.sources.dispatch import SqlEvent  # noqa: E402
from sharpit.engine.sqla import listeners as sqla_listeners  # noqa: E402
from sharpit.engine.sqltext import Dialect  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

_HANDLES: list[SharpitHandle] = []


class FakeSink:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sql: list[tuple[SqlEvent, tuple[str, int, str] | None]] = []

    def on_sql(self, event: SqlEvent, test: tuple[str, int, str] | None) -> None:
        self.sql.append((event, test))
        if self.fail:
            raise RuntimeError("sink broke")

    def on_exception(self, exc: BaseException, source: str, test: tuple[str, int, str] | None) -> None:
        del exc, source, test

    def on_escaped(self, exc: BaseException) -> None:
        del exc

    def register_app(self, app: object) -> None:
        del app


@pytest.fixture(autouse=True)
def _clean_slate() -> Iterator[None]:
    sqla.detach_all()
    dispatch.set_session_sink(None)
    yield
    while _HANDLES:
        _HANDLES.pop().uninstall_capture()
    dispatch.set_session_sink(None)
    sqla.detach_session()
    sqla.detach_all()


def _install(**options: Any) -> SharpitHandle:
    handle = install(FastAPI(), **{"enabled": "ON", "show_banner": False, **options})
    _HANDLES.append(handle)
    return handle


def _sql(handle: SharpitHandle) -> list[str]:
    recorder = handle.context.capture.sql_trace
    assert recorder is not None
    return [e["sql"] for e in recorder.report([])["entries"]]


def _event(sql: str = "select 1", **fields: Any) -> SqlEvent:
    values: dict[str, Any] = {
        "source": "sqlite3", "sql": sql, "parameters": None, "executemany": False, "batch_size": None,
        "started_ns": 0, "duration_ns": 1000, "rowcount": 1, "error": None, "connection_id": None, "engine": None,
        "dialect": Dialect.SQLITE,
    }  # fmt: skip
    return SqlEvent(**{**values, **fields})


def _request(handle: SharpitHandle) -> RequestInfo:
    return RequestInfo("r1", handle.context.context_id, "GET", "/x", None, 0, None)


def test_emit_routes_to_request_context():
    first, second = _install(), _install()
    token = REQUEST.set(_request(second))
    try:
        dispatch.emit(_event("select 'request'"))
    finally:
        REQUEST.reset(token)
    assert _sql(second) == ["select ?"]
    assert _sql(first) == []


def test_emit_outside_request_uses_engine_holder():
    engine = sa.create_engine("sqlite://")
    holder, other = _install(engines=[engine]), _install()
    dispatch.emit(_event("select 'held'", engine=engine))
    assert _sql(holder) == ["select ?"]
    assert _sql(other) == []


def test_emit_single_context_fallback():
    only = _install()
    dispatch.emit(_event("select 'only'"))
    assert _sql(only) == ["select ?"]
    _install()
    dispatch.emit(_event("select 'two contexts'"))  # no engine, two contexts: nobody owns it
    assert _sql(only) == ["select ?"]


def test_emit_internal_skipped():
    handle = _install()
    token = INTERNAL.set(True)
    try:
        dispatch.emit(_event("select 'internal'"))
    finally:
        INTERNAL.reset(token)
    assert _sql(handle) == []
    dispatch.emit(_event("select 'visible'"))
    assert _sql(handle) == ["select ?"]


def test_emit_calls_session_sink_with_test_tag():
    sink = FakeSink()
    dispatch.set_session_sink(sink)
    token = TEST.set(("tests/test_a.py::test_one", 1, "call"))
    try:
        dispatch.emit(_event("select 'tagged'"))
    finally:
        TEST.reset(token)
    dispatch.emit(_event("select 'untagged'"))
    assert [test for _, test in sink.sql] == [("tests/test_a.py::test_one", 1, "call"), None]
    assert dispatch.session_sink() is sink


def test_emit_without_sink_no_error():
    handle = _install()
    assert dispatch.session_sink() is None
    dispatch.emit(_event("select 'no sink'"))
    assert _sql(handle) == ["select ?"]


def test_emit_never_raises(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    handle = _install()
    recorder = handle.context.capture.sql_trace
    assert recorder is not None

    def broken(*_a: object, **_k: object) -> None:
        raise RuntimeError("recorder broke")

    monkeypatch.setattr(recorder, "record", broken)
    with caplog.at_level(logging.WARNING, logger="sharpit"):
        dispatch.emit(_event())
        dispatch.emit(_event())
    warnings = [r for r in caplog.records if "sql statement" in r.getMessage()]
    assert len(warnings) == 1


def test_sink_raises_query_unaffected(caplog: pytest.LogCaptureFixture):
    sink = FakeSink(fail=True)
    dispatch.set_session_sink(sink)
    assert sqla.attach_session() is True
    engine = sa.create_engine("sqlite://")
    with caplog.at_level(logging.WARNING, logger="sharpit"), engine.connect() as conn:
        assert conn.execute(sa.text("select 41 + 1")).scalar() == 42
    assert len(sink.sql) == 1


def test_sqla_listener_feeds_sink_without_context():
    sink = FakeSink()
    dispatch.set_session_sink(sink)
    assert sqla.attach_session() is True
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(sa.text("select 1"))
    assert [e.source for e, _ in sink.sql] == ["sqlalchemy"]
    assert dispatch.engine_drivers() == {"pysqlite"}


def test_context_removal_keeps_session_listeners():
    dispatch.set_session_sink(FakeSink())
    assert sqla.attach_session() is True
    handle = _install()
    assert all(sqla.attached().values())
    sqla.remove(handle.context)  # an app's lifespan shutdown
    assert all(sqla.attached()[e] for e in sqla.STATEMENT_EVENTS)
    sqla.detach_session()
    assert not any(sqla.attached()[e] for e in sqla.STATEMENT_EVENTS)


def test_sql_event_is_a_tuple():
    """Coordinator's call 2026-11-01: per-statement cost; a NamedTuple builds ~40x faster than a frozen dataclass."""
    assert issubclass(SqlEvent, tuple)


def test_before_returns_early_without_targets_or_sink(monkeypatch: pytest.MonkeyPatch):
    """Two contexts, none holds the engine, no sink: nobody can receive the statement, so nothing is timed or built."""
    _install()
    _install()
    named: list[object] = []
    monkeypatch.setattr(sqla_listeners, "_named", lambda *a: named.append(a) or (None, None))
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        conn.exec_driver_sql("select 1")
    assert named == []


def test_dialect_failure_in_one_context_still_delivers_to_others(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _install(), _install()
    real_dialect = dispatch.event_dialect

    def flaky_dialect(event: SqlEvent, family: Any) -> Dialect:
        fam = family()
        if fam is not None and fam.context_id == first.context.context_id:
            raise RuntimeError("dialect boom")
        return real_dialect(event, lambda: fam)

    monkeypatch.setattr(dispatch, "application_family", lambda ctx: ctx)
    monkeypatch.setattr(dispatch, "event_dialect", flaky_dialect)
    dispatch.deliver(_event("select 'ok'"), [first.context, second.context])
    assert _sql(first) == []
    assert _sql(second) == ["select ?"]


def test_context_paused_or_suspended_between_routing_and_recording_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle = _install()
    recorder = handle.context.capture.sql_trace
    assert recorder is not None
    recorder.capture_call_site = True
    handle.context.capture.journal = None
    assert handle.context.capture.sink_matcher is None

    sites: list[object] = []
    monkeypatch.setattr(dispatch, "call_site", lambda arg: sites.append(arg) or "app:fn")

    targets = dispatch.recording(None, "sqlite3")
    assert targets == [handle.context]
    recorder.recording = False
    dispatch.deliver(_event("select 'paused'"), targets)
    assert _sql(handle) == []
    assert sites == []

    recorder.recording = True
    targets = dispatch.recording(None, "sqlite3")
    assert targets == [handle.context]
    handle.context.capture.suspended_sources.add("sqlite3")
    dispatch.deliver(_event("select 'suspended'"), targets)
    assert _sql(handle) == []
    assert sites == []


def _non_app_executor() -> Callable[[int, Any, Any], Any]:
    namespace: dict[str, Any] = {}
    source = (
        "def execute_nested(depth, conn, statement):\n"
        "    if depth <= 1:\n"
        "        return conn.execute(statement)\n"
        "    return execute_nested(depth - 1, conn, statement)\n"
    )
    exec(compile(source, "<library>", "exec"), namespace)
    return namespace["execute_nested"]


def test_sqla_listener_finds_application_frame_at_last_counted_depth() -> None:
    engine = sa.create_engine("sqlite://")
    handle = _install(engines=[engine])
    recorder = handle.context.capture.sql_trace
    assert recorder is not None

    sqla_depths: list[int] = []

    def measure_depth(*_args: object) -> None:
        frame = sys._getframe(1)  # noqa: SLF001 - SQLAlchemy dispatcher frame directly above after_cursor_execute
        depth = 0
        while frame is not None and not is_application_frame(frame.f_code.co_filename):
            depth += 1
            frame = frame.f_back
        sqla_depths.append(depth)

    sa.event.listen(sa.engine.Engine, "after_cursor_execute", measure_depth)
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("select 0"))
    finally:
        sa.event.remove(sa.engine.Engine, "after_cursor_execute", measure_depth)

    assert len(sqla_depths) == 1
    pad = MAX_CALL_SITE_FRAMES - 1 - sqla_depths[0]
    assert pad >= 1

    execute_nested = _non_app_executor()
    recorder.clear()
    with engine.connect() as conn:
        execute_nested(pad, conn, sa.text("select 64"))
        execute_nested(pad + 1, conn, sa.text("select 65"))

    entries = recorder.report([])["entries"]
    assert len(entries) == 2
    site_at_64 = entries[1]["callSite"]
    site_at_65 = entries[0]["callSite"]
    assert site_at_64 is not None
    assert site_at_64.startswith(f"{__name__}:test_sqla_listener_finds_application_frame_at_last_counted_depth:")
    assert site_at_65 is None
