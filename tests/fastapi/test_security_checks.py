"""The security checks in an installed console: with request values off, from the next request, and gone with it."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import sys
import weakref
import xml.sax
import xml.sax.expatreader
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.engine.sensors.check_lane import cipher_libraries

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.guard import PANEL_ACCESS_DENIED
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.watch import Argument, Watch
from sharpit.fastapi.adapter import SharpitHandle

API = "/sharpit/api"
CRYPTO = "sharpit_test_crypto"
SWITCH = f"{API}/java-agent/sensors/security-sinks"
BUILT_IN = checks.CHECK_GROUPS  # what an installed console watches, before the fixture puts its one group in place


def _ids() -> list[str | None]:
    return [sys.monitoring.get_tool(i) for i in TOOL_IDS]


def _import_crypto() -> ModuleType:
    module = ModuleType(CRYPTO)
    exec(compile("def digest(name):\n    return name\n", "crypto.py", "exec"), module.__dict__)
    sys.modules[CRYPTO] = module
    return module


@pytest.fixture(autouse=True)
def _one_group(monkeypatch: pytest.MonkeyPatch, recorded_audit_hook: list[Any]) -> Iterator[None]:
    if _ids() != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    watch = Watch(CRYPTO, "digest", lambda name: name if name == "MD5" else None, (Argument("name"),))
    group = checks.GroupSpec("weak-digests", "weak digests", checks.WEAK_DIGEST, (watch,))
    monkeypatch.setattr(checks, "CHECK_GROUPS", (group,))
    yield
    sys.modules.pop(CRYPTO, None)
    left = _ids()
    for tool_id, owner in zip(TOOL_IDS, left, strict=True):
        if owner == "sharpit":
            sys.monitoring.free_tool_id(tool_id)
    assert left == [None, None]


def _app(tmp_path: Path, **options: Any) -> tuple[FastAPI, SharpitHandle]:
    app = FastAPI()

    @app.get("/sign/{name}")
    def sign(name: str) -> str:
        sys.modules[CRYPTO].digest(name)
        return name

    @app.get("/idle")
    def idle() -> str:
        return "ok"

    settings: dict[str, Any] = {"enabled": "ON", "agent_sensors": ("security-sinks",), **options}
    handle = install(app, show_banner=False, config_scan=False, state_dir=str(tmp_path / "state"), **settings)
    return app, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


def _sensor(client: TestClient) -> dict[str, Any]:
    return client.get(f"{API}/side-effects/sensor", params={"sensor": "security-sinks"}).json()


def test_checks_run_with_request_values_off_and_hold_nothing(tmp_path: Path) -> None:
    _import_crypto()
    app, handle = _app(tmp_path)
    with _client(app) as client:
        client.get("/sign/MD5")
        shown = _sensor(client)
    lane = handle.context.capture.sensors
    handle.uninstall_capture()
    assert lane is not None
    assert lane.holder_status() is None
    assert [(row["attribution"], row["kind"], row["target"], row["parameter"]) for row in shown["rows"]] == [
        ("GET /sign/{name}", "weak digest", "MD5", None)
    ]
    assert shown["sensor"]["state"] == "recording"


def test_an_installed_console_lists_a_parser_that_resolves_external_entities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checks, "CHECK_GROUPS", BUILT_IN)
    app, handle = _app(tmp_path)

    @app.get("/feed")
    def feed() -> str:
        xml.sax.make_parser().setFeature(xml.sax.handler.feature_external_ges, True)
        return "ok"

    with _client(app) as client:
        client.get("/idle")
        before = _sensor(client)["rows"]
        client.get("/feed")
        shown = _sensor(client)
    handle.uninstall_capture()
    [row] = shown["rows"] or [{}]
    assert before == []
    assert (row.get("attribution"), row.get("target")) == ("GET /feed", "xml.sax.expatreader.ExpatParser")
    assert "XML parsers" in shown["sensor"]["reason"]


def test_an_installed_console_lists_a_weak_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "CHECK_GROUPS", BUILT_IN)
    app, handle = _app(tmp_path)

    @app.get("/etag")
    def etag(strong: bool) -> str:
        return hashlib.new("sha256" if strong else "md5", b"tea").hexdigest()

    with _client(app) as client:
        client.get("/etag?strong=true")
        before = _sensor(client)["rows"]
        client.get("/etag?strong=false")
        shown = _sensor(client)
    handle.uninstall_capture()
    found = [(row["attribution"], row["kind"], row["target"]) for row in shown["rows"]]
    assert before == []  # nor for a digest that serving the request and reading the report ask for
    assert found == [("GET /etag", "weak digest", "md5")]
    assert "weak digests" in shown["sensor"]["reason"]


def test_an_installed_console_lists_a_weak_cipher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "CHECK_GROUPS", BUILT_IN)
    app, handle = _app(tmp_path)
    aes = cipher_libraries()["Crypto.Cipher.AES"]

    @app.get("/seal")
    def seal(mode: int) -> str:
        aes.new(b"a key", mode)
        return "ok"

    with _client(app) as client:
        waiting = _sensor(client)["sensor"]["reason"]
        monkeypatch.setitem(sys.modules, "Crypto.Cipher.AES", aes)
        client.get("/seal?mode=11")
        before = _sensor(client)["rows"]
        client.get("/seal?mode=1")
        shown = _sensor(client)
    handle.uninstall_capture()
    found = [(row["attribution"], row["kind"], row["target"], row["origin"]) for row in shown["rows"]]
    assert "Crypto.Cipher.AES" in waiting
    assert before == []
    assert found == [("GET /seal", "weak cipher", "AES/ECB", "application")]
    assert "weak ciphers of Crypto" in shown["sensor"]["reason"]


def test_httpx_sends_belong_to_the_request_that_made_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    watch = Watch("httpx", "AsyncClient.send", lambda request: request, (Argument("request", None),))
    monkeypatch.setattr(checks, "CHECK_GROUPS", (checks.GroupSpec("sends", "sends", checks.WEAK_DIGEST, (watch,)),))
    app, handle = _app(tmp_path)
    both_sending = asyncio.Barrier(2)

    async def answer(_request: httpx.Request) -> httpx.Response:
        await both_sending.wait()  # neither send ends before the other one has begun
        return httpx.Response(200)

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://upstream.invalid")

    @app.get("/first")
    async def first() -> int:
        return (await upstream.get("/a")).status_code

    @app.get("/second")
    async def second() -> int:
        sent = await asyncio.gather(upstream.send(upstream.build_request("GET", "/b")))
        return sent[0].status_code

    async def both() -> list[int]:
        transport = httpx.ASGITransport(app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as host:
            answers = await asyncio.wait_for(asyncio.gather(host.get("/first"), host.get("/second")), 10)
        return [answer.status_code for answer in answers]

    statuses = asyncio.run(both())
    rows = _sensor(_client(app))["rows"]
    handle.uninstall_capture()
    found = {row["attribution"]: (row["target"], row["origin"], row["count"]) for row in rows}
    assert statuses == [200, 200]
    assert found["GET /first"] == ("Request", "library", 1)
    assert found["GET /second"] == ("Request", "unknown", 1)


def test_a_module_imported_after_install_is_watched_on_the_next_request(tmp_path: Path) -> None:
    app, handle = _app(tmp_path)
    with _client(app) as client:
        client.get("/idle")
        waiting = _sensor(client)["sensor"]["reason"]
        _import_crypto()
        client.get("/sign/MD5")
        rows = _sensor(client)["rows"]
    handle.uninstall_capture()
    assert f"weak digests (waiting for {CRYPTO})" in waiting
    assert [row["count"] for row in rows] == [1]


def test_reports_claim_and_import_nothing(tmp_path: Path) -> None:
    app, handle = _app(tmp_path)
    with _client(app) as client:
        client.get("/idle")
        client.get(f"{API}/side-effects")
        imported = CRYPTO in sys.modules
        _import_crypto()
        reads = ("side-effects", "side-effects/sensor?sensor=security-sinks", "java-agent", "overview")
        statuses = [client.get(f"{API}/{path}").status_code for path in reads]
        after_reads = _ids()
        client.get("/idle")
        after_request = _ids()
    handle.uninstall_capture()
    assert statuses == [200] * 4
    assert imported is False
    assert after_reads == [None, None]
    assert after_request == ["sharpit", None]


@pytest.mark.parametrize(
    "options", [{"enabled": "OFF"}, {"agent_sensors": ()}, {"agent_sensors": ("files",)}], ids=["off", "none", "files"]
)
def test_inactive_install_claims_no_tool_id(tmp_path: Path, options: dict[str, Any]) -> None:
    _import_crypto()
    app, handle = _app(tmp_path, **options)
    with _client(app) as client:
        client.get("/sign/MD5")
        during = _ids()
    handle.uninstall_capture()
    assert during == [None, None]


def test_the_action_switches_the_checks_with_request_values_off(tmp_path: Path) -> None:
    _import_crypto()
    app, handle = _app(tmp_path, agent_sensors=("files",))
    with _client(app) as client:
        response = client.post(SWITCH, json={"enabled": True})
        on = _ids()
        client.get("/sign/MD5")
        rows = _sensor(client)["rows"]
        client.post(SWITCH, json={"enabled": False})
        off = _ids()
    handle.uninstall_capture()
    assert response.status_code == 200
    assert on == ["sharpit", None]
    assert len(rows) == 1
    assert off == [None, None]


def test_switch_on_a_read_only_panel_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARPIT_PANELS_JAVA_AGENT_READ_ONLY", "true")
    _import_crypto()
    app, handle = _app(tmp_path, agent_sensors=("files",))
    with _client(app) as client:
        response = client.post(SWITCH, json={"enabled": True})
        ids = _ids()
    handle.uninstall_capture()
    assert (response.status_code, response.json()["error"]) == (403, PANEL_ACCESS_DENIED)
    assert ids == [None, None]


@pytest.mark.parametrize("stop", ["suspend", "shutdown", "uninstall"])
def test_every_way_of_stopping_the_console_frees_the_tool_id(tmp_path: Path, stop: str) -> None:
    _import_crypto()
    app, handle = _app(tmp_path)
    during = _ids()
    if stop == "suspend":
        handle.context.capture.hooks.suspend()
    elif stop == "shutdown":
        with _client(app):
            pass
    else:
        handle.uninstall_capture()
    after = _ids()
    handle.uninstall_capture()
    assert during == ["sharpit", None]
    assert after == [None, None]


def test_the_watch_keeps_no_uninstalled_application_alive(tmp_path: Path) -> None:
    _import_crypto()
    app, handle = _app(tmp_path)
    lane = weakref.ref(handle.context.capture.sensors)
    handle.uninstall_capture()
    del app, handle
    gc.collect()
    assert lane() is None
