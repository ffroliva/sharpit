"""The Side Effects report as an installed console wires it: holder line, security-sinks coverage, start time."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.pytest_plugin.inprocess import without_driver_modules

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.sensors.sinks import checks
from sharpit.fastapi.adapter import SharpitHandle

API = "/sharpit/api"
SINKS = ("processes", "files", "security-sinks")
HOLDER = "Request-value matching: "
_HANDLES: list[SharpitHandle] = []


@pytest.fixture(autouse=True)
def _uninstalled() -> Iterator[None]:
    yield
    while _HANDLES:
        _HANDLES.pop().uninstall_capture()


def _app(tmp_path: Path, **options: Any) -> tuple[FastAPI, SharpitHandle]:
    app = FastAPI()
    handle = install(
        app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path / "state"), **options
    )
    _HANDLES.append(handle)
    return app, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


def _report(handle: SharpitHandle) -> dict[str, Any]:
    return handle.context.capture.side_effects.report()


def _holder_line(handle: SharpitHandle) -> str | None:
    return next((line for line in _report(handle)["limitations"] if line.startswith(HOLDER)), None)


OFF_REASON = (
    "The sensor is off. Request-value matching is off:"
    " set SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true and restart the application "
    "to check whether request input reaches SQL text, a command, a file path, an outbound URL, an expression, or "
    "a template."
)


def _sink_sensor(handle: SharpitHandle) -> dict[str, Any]:
    return next(sensor for sensor in _report(handle)["sensors"] if sensor["id"] == "security-sinks")


@pytest.mark.usefixtures("no_early_sqlite")
def test_the_holder_line_is_emitted_with_zero_counts_whenever_the_setting_is_on(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    _app_, handle = _app(tmp_path, agent_sensors=SINKS, agent_security_sinks_request_values=True)
    assert _holder_line(handle) == "Request-value matching: 0 requests held values, 0 sink checks ran."


def test_the_holder_line_reads_the_real_counters_of_the_request_value_holder(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    app, handle = _app(tmp_path, agent_sensors=SINKS, agent_security_sinks_request_values=True)

    @app.get("/read/{name}")
    def read_path(name: str) -> str:
        for hook in recorded_audit_hook:
            hook("open", (f"reports/{name}.csv", "r", 0))
        return name

    with _client(app) as client:
        assert client.get("/read/quarterly").status_code == 200
        line = _holder_line(handle)
    assert line is not None
    assert line.startswith("Request-value matching: 1 requests held values, ")
    assert " 0 sink checks ran" not in line


def test_no_holder_line_while_the_setting_is_off(tmp_path: Path, recorded_audit_hook: list[Any]) -> None:
    _app_, handle = _app(tmp_path, agent_sensors=("processes", "files"))
    assert _holder_line(handle) is None


def test_the_security_sinks_sensor_off_names_the_setting_and_the_restart(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    _app_, handle = _app(tmp_path, agent_sensors=("processes", "files"))
    sensor = _sink_sensor(handle)
    assert sensor["reason"] == OFF_REASON
    assert sensor["state"] == "disabled"


def _forget_watched_libraries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "CHECK_GROUPS", ())
    for name in ("jinja2.environment", "httpx", "httpx2", "aiohttp.connector"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_the_security_sinks_sensor_on_names_the_sinks_it_checks(
    tmp_path: Path, recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _forget_watched_libraries(monkeypatch)
    _app_, handle = _app(tmp_path, agent_sensors=SINKS, agent_security_sinks_request_values=True)
    sensor = _sink_sensor(handle)
    assert sensor["reason"] == (
        "Security checks: none run. Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
        " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
        " templates given to Jinja2 as text (waiting for jinja2.environment);"
        " outbound URLs of httpx.Client (waiting for httpx); outbound URLs of httpx.AsyncClient (waiting for httpx);"
        " outbound URLs of httpx2.Client (waiting for httpx2);"
        " outbound URLs of httpx2.AsyncClient (waiting for httpx2);"
        " outbound URLs of aiohttp.ClientSession (waiting for aiohttp.connector);"
        " commands through the processes sensor;"
        " file paths through the files sensor."
    )
    assert sensor["state"] == "recording"


def test_the_security_sinks_sensor_names_a_sink_whose_sensor_is_off(
    tmp_path: Path, recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _forget_watched_libraries(monkeypatch)
    _app_, handle = _app(
        tmp_path, agent_sensors=("processes", "security-sinks"), agent_security_sinks_request_values=True
    )
    reason = _sink_sensor(handle)["reason"]
    assert reason == (
        "Security checks: none run. Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
        " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
        " templates given to Jinja2 as text (waiting for jinja2.environment);"
        " outbound URLs of httpx.Client (waiting for httpx); outbound URLs of httpx.AsyncClient (waiting for httpx);"
        " outbound URLs of httpx2.Client (waiting for httpx2);"
        " outbound URLs of httpx2.AsyncClient (waiting for httpx2);"
        " outbound URLs of aiohttp.ClientSession (waiting for aiohttp.connector);"
        " commands through the processes sensor;"
        " not file paths: the files sensor is off."
    )


def test_the_lifespan_startup_does_not_move_the_overview_start_time(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    app, handle = _app(tmp_path)
    before = handle.context.started_at_ms
    time.sleep(0.02)
    with _client(app) as client:
        started_at = client.get(f"{API}/overview").json()["run"]["startedAt"]
    assert started_at == before
    assert handle.context.capture.ready_at_ms is not None


@pytest.mark.needs_sqlalchemy
def test_a_connection_that_was_closed_before_the_installation_is_no_gap(
    tmp_path: Path, recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An application checks its database at start: the statement fails, the engine is disposed, the error is kept."""
    sa = pytest.importorskip("sqlalchemy")
    without_driver_modules(monkeypatch)  # the memory is scanned, without the connections of other tests
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'clinic.db'}")
    with pytest.raises(sa.exc.OperationalError) as kept, engine.begin() as connection:
        connection.exec_driver_sql("SELECT name FROM nowhere")
    del connection
    engine.dispose()
    del engine
    _app_, handle = _app(tmp_path, agent_sensors=SINKS, agent_security_sinks_request_values=True)
    assert _holder_line(handle) == "Request-value matching: 0 requests held values, 0 sink checks ran."
    assert kept.value is not None
