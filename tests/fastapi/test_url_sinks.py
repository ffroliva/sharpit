"""End-to-end outbound-URL security sinks over FastAPI and local 127.0.0.1 HTTP servers (L3.10 Part B)."""

from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import os
import subprocess
import sys
import textwrap
import threading
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import SideEffectGuard

from fastapi import BackgroundTasks, FastAPI
from sharpit import install

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
SEEN_ONCE = " Seen in one request so far."


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    received_bodies: list[bytes] = []
    received_paths: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        self.received_paths.append(self.path)
        self._send_json(200, {"results": [{"vulns": []}], "data": []})

    def do_POST(self) -> None:  # noqa: N802
        self.received_paths.append(self.path)
        if "transfer-encoding" in {k.lower(): v for k, v in self.headers.items()}:
            body = self._read_chunked()
        else:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
        self.received_bodies.append(body)
        self._send_json(200, {"results": [{"vulns": []}], "data": []})

    def _read_chunked(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            line = self.rfile.readline().strip()
            size = int(line, 16)
            if size == 0:
                self.rfile.readline()
                break
            chunks.append(self.rfile.read(size))
            self.rfile.readline()
        return b"".join(chunks)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


@contextlib.contextmanager
def _local_server() -> Iterator[tuple[str, list[bytes], list[str]]]:
    bodies: list[bytes] = []
    paths: list[str] = []

    class Handler(_RecordingHandler):
        received_bodies = bodies
        received_paths = paths

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", bodies, paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def live_audit(recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    def fire(event: str, *args: Any) -> None:
        for hook in recorded_audit_hook:
            hook(event, args)

    monkeypatch.setattr(sys, "audit", fire)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    yield recorded_audit_hook


def _setup(tmp_path: Path, **options: Any) -> tuple[FastAPI, Any]:
    app = FastAPI()
    install_kwargs: dict[str, Any] = {
        "enabled": "ON",
        "show_banner": False,
        "config_scan": False,
        "state_dir": str(tmp_path / "state"),
        "mcp_enabled": "ON",
        "agent_sensors": ("processes", "files", "security-sinks"),
        "agent_security_sinks_request_values": True,
    }
    install_kwargs.update(options)
    handle = install(app, **install_kwargs)
    return app, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=LOCAL)


def _sensor(client: TestClient, handle: Any = None) -> dict[str, Any]:
    if handle is not None and (se := handle.context.capture.side_effects) is not None and se.store.pending is not None:
        se.store.pending._last_read = 0
    return client.get(f"{API}/side-effects/sensor?sensor=security-sinks").json()


def test_b5_one_urlopen_produces_one_row_and_unsent_request_is_checked(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with _local_server() as (base, _bodies, paths):

        @app.get("/fetch")
        def fetch(q: str) -> str:
            with opener.open(f"{base}/items/{q}/42?token=secret99&search={q}#frag", timeout=5) as resp:
                resp.read()
            return "ok"

        @app.get("/unsent")
        def unsent(q: str) -> str:
            # Userinfo causes Python 3.13 http.client.connect to reject before sending; urllib.Request still fires
            with contextlib.suppress(Exception):
                opener.open(f"http://user:pw@127.0.0.1:9/intent/{q}?k=v", timeout=1)
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/fetch?q=alice-smith").status_code == 200
                rows_after_fetch = _sensor(client, handle)["rows"]
                assert client.get("/unsent?q=bob-jones").status_code == 200
                rows_after_unsent = _sensor(client, handle)["rows"]
        finally:
            handle.uninstall_capture()

    assert len(paths) == 1
    assert len(rows_after_fetch) == 1
    row = rows_after_fetch[0]
    assert row["kind"] == "outbound URL"
    assert row["target"] == f"{base}/items/{{q}}/{{id}}?token&search"
    assert row["location"] is None
    assert row["parameter"] == "q"
    assert row["detail"] == (
        "Request input reached this outbound URL unchanged: the value of `q` appeared in it. "
        "Check that it is validated or encoded, and cannot change the host." + SEEN_ONCE
    )
    assert "secret99" not in json.dumps(rows_after_fetch)
    assert "alice-smith" not in json.dumps(rows_after_fetch)
    assert len(rows_after_unsent) == 2
    assert any(r["target"] == "http://127.0.0.1:9/intent/{q}?k" for r in rows_after_unsent)


def test_http_client_urllib3_and_requests_strip_userinfo_headers_and_mask_matrix_at_every_exposure(
    tmp_path: Path, live_audit: list[Any]
) -> None:
    del live_audit
    urllib3 = pytest.importorskip("urllib3")
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path, expose_values="FULL", mask_secrets=False)
    host_port_secret = "pa%3Assword9"

    with _local_server() as (base, _bodies, _paths):
        host_port = base.removeprefix("http://")
        host, port_s = host_port.split(":")
        port = int(port_s)

        @app.get("/hc")
        def via_http_client(q: str) -> str:
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request("POST", f"/hc/{q};jsessionid=XYZ?x={q}", body=b"payload=body")
                conn.getresponse().read()
            finally:
                conn.close()
            return "ok"

        @app.get("/u3")
        def via_urllib3(q: str) -> str:
            pool = urllib3.PoolManager()
            try:
                resp = pool.request("GET", f"http://user:{host_port_secret}@{host_port}/u3/{q}?k={q}#frag", timeout=5)
                _ = resp.data
            finally:
                pool.clear()
            return "ok"

        @app.get("/req")
        def via_requests(q: str) -> str:
            session = requests.Session()
            session.trust_env = False
            try:
                session.get(
                    f"http://user:{host_port_secret}@{host_port}/req/{q};sid=XYZ?k={q}#frag",
                    headers={"Authorization": "Basic dXNlcjpwYTpzcw=="},
                    timeout=5,
                )
            finally:
                session.close()
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/hc?q=alice-hc").status_code == 200
                assert client.get("/u3?q=alice-u3").status_code == 200
                assert client.get("/req?q=alice-rq").status_code == 200
                rows = _sensor(client, handle)["rows"]
        finally:
            handle.uninstall_capture()

    by_route = {r["attribution"]: r for r in rows}
    assert set(by_route) == {"GET /hc", "GET /u3", "GET /req"}
    assert by_route["GET /hc"]["target"] == f"{base}/hc/{{q}};jsessionid=******?x"
    assert by_route["GET /u3"]["target"] == f"{base}/u3/{{q}}?k"
    assert by_route["GET /req"]["target"] == f"{base}/req/{{q}};sid=******?k"
    dumped = json.dumps(rows)
    for forbidden in ("XYZ", "pa:ssword9", "pa%3Assword9", "dXNlcjpwYTpzcw==", "alice-hc", "alice-u3", "alice-rq"):
        assert forbidden not in dumped


def test_b1_generator_and_file_like_bodies_reach_server_unchanged(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path)

    with _local_server() as (base, bodies, _paths):
        host, port_s = base.removeprefix("http://").split(":")
        port = int(port_s)

        @app.get("/gen")
        def send_gen(q: str) -> str:
            def chunks() -> Iterator[bytes]:
                yield b"first-"
                yield b"second"

            session = requests.Session()
            session.trust_env = False
            try:
                session.post(f"{base}/upload/{q}", data=chunks(), timeout=5)
            finally:
                session.close()
            return "ok"

        @app.get("/filelike")
        def send_filelike(q: str) -> str:
            class FileBody:
                def __init__(self, data: bytes) -> None:
                    self._pos = 0
                    self._data = data

                def read(self, size: int = -1) -> bytes:
                    if self._pos >= len(self._data):
                        return b""
                    end = len(self._data) if size < 0 else self._pos + size
                    chunk = self._data[self._pos : end]
                    self._pos = end
                    return chunk

            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request(
                    "POST",
                    f"/upload/{q}",
                    body=FileBody(b"file-body-content"),
                    headers={"Content-Length": str(len(b"file-body-content"))},
                )
                conn.getresponse().read()
            finally:
                conn.close()
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/gen?q=alice-gen").status_code == 200
                assert client.get("/filelike?q=alice-file").status_code == 200
                rows = _sensor(client, handle)["rows"]
        finally:
            handle.uninstall_capture()

    assert bodies == [b"first-second", b"file-body-content"]
    assert len(rows) == 2


def test_numeric_url_value_waits_for_confirmation_across_two_requests(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with _local_server() as (base, _bodies, _paths):

        @app.get("/item")
        def item(id: str) -> str:  # noqa: A002
            with opener.open(f"{base}/orders?id={id}", timeout=5) as resp:
                resp.read()
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/item?id=4242").status_code == 200
                assert _sensor(client, handle)["rows"] == []
                assert client.get("/item?id=4242").status_code == 200
                assert _sensor(client, handle)["rows"] == []
                assert client.get("/item?id=4343").status_code == 200
                report = _sensor(client, handle)
        finally:
            handle.uninstall_capture()

    rows = report["rows"]
    assert len(rows) == 1
    assert rows[0]["target"] == f"{base}/orders?id"
    assert SEEN_ONCE not in rows[0]["detail"]


def test_b9_httpx_and_aiohttp_in_sys_modules_report_unobserved_status(
    tmp_path: Path, live_audit: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    monkeypatch.setitem(sys.modules, "aiohttp", object())
    with _client(app) as client:
        report = client.get(f"{API}/side-effects").json()
        sensor = _sensor(client, handle)
        mcp = client.post(
            f"{API}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_side_effects", "arguments": {}},
            },
        ).json()
    handle.uninstall_capture()

    for limitations in (
        report["limitations"],
        sensor["limitations"],
        mcp["result"]["structuredContent"]["limitations"],
    ):
        assert any("httpx and aiohttp use socket events" in line and "not observed" in line for line in limitations)
        assert any("body chunk shaped like an HTTP/1.x request line" in line for line in limitations)


def test_b9_neither_httpx_nor_aiohttp_in_sys_modules_omits_unobserved_line(
    tmp_path: Path, live_audit: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    del live_audit
    from sharpit.engine.collectors.sideeffects.service import SideEffectsService

    app, handle = _setup(tmp_path)
    try:
        monkeypatch.delitem(sys.modules, "httpx", raising=False)
        monkeypatch.delitem(sys.modules, "aiohttp", raising=False)
        lines = SideEffectsService(handle.context.capture, handle.context.masker).limitations()
    finally:
        handle.uninstall_capture()

    assert not any("not observed" in line for line in lines)


def test_url_sink_reads_have_no_side_effects(live_audit: list[Any], no_side_effects: SideEffectGuard) -> None:
    del live_audit
    app, handle = _setup(no_side_effects.state_dir.parent, state_dir=str(no_side_effects.state_dir))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with _local_server() as (base, _bodies, _paths):

        @app.get("/fetch")
        def fetch(q: str) -> str:
            with opener.open(f"{base}/items/{q}?k=v", timeout=5) as resp:
                resp.read()
            return "ok"

        no_side_effects.unblock_network()
        try:
            with _client(app) as client:
                assert client.get("/fetch?q=alice-smith").status_code == 200
                no_side_effects.rebaseline()
                no_side_effects.block_network()
                sensor = _sensor(client, handle)
                overview = client.get(f"{API}/side-effects").json()
                mcp = client.post(
                    f"{API}/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "get_side_effects", "arguments": {}},
                    },
                ).json()
        finally:
            handle.uninstall_capture()

    no_side_effects.verify()
    assert len(sensor["rows"]) == 1
    assert overview["available"] is True
    assert "alice-smith" not in json.dumps([sensor, overview, mcp])


def test_real_addaudithook_in_child_process_records_one_row_per_urlopen(tmp_path: Path) -> None:
    code = textwrap.dedent(
        """
        import http.server, json, threading, urllib.request
        from fastapi import BackgroundTasks, FastAPI
        from fastapi.testclient import TestClient
        from sharpit import install

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
            def log_message(self, *args): pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        app = FastAPI()
        handle = install(
            app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            agent_sensors=("processes", "files", "security-sinks"),
            agent_security_sinks_request_values=True,
        )

        @app.get("/go")
        def go(q: str) -> str:
            with opener.open(f"{base}/p/{q}?t=1", timeout=5) as r:
                r.read()
            return "ok"

        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            client.get("/go?q=alice-child")
            rows = client.get("/sharpit/api/side-effects/sensor?sensor=security-sinks").json()["rows"]
        handle.uninstall_capture()
        server.shutdown()
        server.server_close()
        print(json.dumps({"count": len(rows), "target": rows[0]["target"] if rows else None, "base": base}))
        """
    )
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    done = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["count"] == 1
    assert out["target"] == f"{out['base']}/p/{{q}}?t"


def test_b6_internal_osv_epss_and_github_sends_are_never_checked(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    from sharpit.engine.collectors.github.client import GitHubApiClient
    from sharpit.engine.collectors.vulns.epss import EpssClient
    from sharpit.engine.collectors.vulns.osv import OsvClient

    class _LocalHttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
            return self.do_open(http.client.HTTPConnection, req)

    app, handle = _setup(tmp_path)
    plain_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    https_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalHttpsHandler())

    with _local_server() as (base, _bodies, paths):
        port = int(base.rsplit(":", 1)[1])

        @app.get("/internal-calls")
        def run_internal_calls(q: str) -> str:
            OsvClient(base_uri=f"{base}/osv/", timeout=5.0, opener=plain_opener).vuln(q)
            EpssClient(base_uri=f"{base}/epss/", timeout=5.0, opener=plain_opener).scores([q])
            GitHubApiClient(
                handle.context.settings,
                lambda _host, _timeout: None,
                opener=https_opener,
                scrub=lambda text: text,
            ).send(f"https://127.0.0.1:{port}/repos/{q}", "repository", "2022-11-28", None, 5.0)
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/internal-calls?q=CVE-2025-99999").status_code == 200
                rows = _sensor(client, handle)["rows"]
        finally:
            handle.uninstall_capture()

    assert len(paths) == 3
    assert rows == []


def test_b11_refused_connection_checks_urllib_but_not_requests(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with _local_server() as (closed_base, _bodies, _paths):
        pass

    @app.get("/refused-urllib")
    def refused_urllib(q: str) -> str:
        with contextlib.suppress(Exception):
            opener.open(f"{closed_base}/u/{q}", timeout=2)
        return "ok"

    @app.get("/refused-requests")
    def refused_requests(q: str) -> str:
        session = requests.Session()
        session.trust_env = False
        try:
            with contextlib.suppress(Exception):
                session.get(f"{closed_base}/r/{q}", timeout=2)
        finally:
            session.close()
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/refused-urllib?q=alice-refused").status_code == 200
            assert client.get("/refused-requests?q=alice-refused").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()

    attributions = [r["attribution"] for r in rows]
    assert attributions == ["GET /refused-urllib"]
    assert rows[0]["target"] == f"{closed_base}/u/{{q}}"


def test_b6_osv_epss_and_github_with_redirect_and_error_produce_no_rows(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    from sharpit.engine.collectors.github.client import GitHubApiClient
    from sharpit.engine.collectors.vulns.epss import EpssClient
    from sharpit.engine.collectors.vulns.osv import OsvClient, OsvError

    class _RedirectAndErrorHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if "/redirect/" in self.path:
                self.send_response(302)
                # a fixed target: every non-error path answers the same body, and no request text reaches a header
                self.send_header("Location", "/target/")
                self.end_headers()
                return
            if "/error/" in self.path:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = json.dumps({"results": [{"vulns": []}], "data": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    class _LocalHttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
            return self.do_open(http.client.HTTPConnection, req)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectAndErrorHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"

    app, handle = _setup(tmp_path)
    plain_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    https_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalHttpsHandler())

    try:

        @app.get("/internal-edge")
        def run_edge(q: str) -> str:
            osv = OsvClient(base_uri=f"{base}/redirect/", timeout=5.0, opener=plain_opener)
            osv.vuln(q)
            with contextlib.suppress(OsvError):
                OsvClient(base_uri=f"{base}/error/", timeout=5.0, opener=plain_opener).vuln(q)
            EpssClient(base_uri=f"{base}/redirect/", timeout=5.0, opener=plain_opener).scores([q])
            EpssClient(base_uri=f"{base}/error/", timeout=5.0, opener=plain_opener).scores([q])
            gh = GitHubApiClient(
                handle.context.settings,
                lambda _host, _timeout: None,
                opener=https_opener,
                scrub=lambda text: text,
            )
            gh.send(f"https://127.0.0.1:{port}/redirect/{q}", "repository", "2022-11-28", None, 5.0)
            gh.send(f"https://127.0.0.1:{port}/error/{q}", "repository", "2022-11-28", None, 5.0)
            return "ok"

        with _client(app) as client:
            assert client.get("/internal-edge?q=CVE-2025-88888").status_code == 200
            rows = _sensor(client, handle)["rows"]

        gh_bad = GitHubApiClient(
            handle.context.settings,
            lambda _host, _timeout: None,
            opener=https_opener,
            scrub=lambda text: text,
        )
        caught: type[BaseException] | None = None
        try:
            gh_bad.send("https://[bad", "repository", "2022-11-28", None, 5.0)
        except BaseException as exc:  # noqa: BLE001
            caught = type(exc)
        assert caught is ValueError
    finally:
        handle.uninstall_capture()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert rows == []


def test_handed_off_url_checked_while_open_not_after_finish(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    import asyncio

    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    release = threading.Event()
    done = threading.Event()
    workers: list[threading.Thread] = []

    with _local_server() as (base, _bodies, _paths):

        @app.get("/open-task")
        async def open_task(q: str) -> str:
            async def child() -> None:
                with opener.open(f"{base}/task/{q}", timeout=5) as resp:
                    resp.read()

            await asyncio.create_task(child())
            return "ok"

        @app.get("/live-bg")
        def live_bg(q: str, background_tasks: BackgroundTasks) -> str:
            def bg_call() -> None:
                with opener.open(f"{base}/bg/{q}", timeout=5) as resp:
                    resp.read()

            background_tasks.add_task(bg_call)
            return "ok"

        @app.get("/post-response")
        def post_response(q: str) -> str:
            def later() -> None:
                release.wait(timeout=5)
                with opener.open(f"{base}/later/{q}", timeout=5) as resp:
                    resp.read()
                done.set()

            worker = threading.Thread(target=later, daemon=True)
            workers.append(worker)
            worker.start()
            return "ok"

        try:
            with _client(app) as client:
                assert client.get("/open-task?q=alice-task").status_code == 200
                status_after_open = handle.context.capture.sensors.holder_status()
                rows_after_open = _sensor(client, handle)["rows"]

                assert client.get("/live-bg?q=bob-bg").status_code == 200
                status_after_bg = handle.context.capture.sensors.holder_status()
                rows_after_bg = _sensor(client, handle)["rows"]

                assert client.get("/post-response?q=carol-post").status_code == 200
                release.set()
                assert done.wait(timeout=5)
                status_after_post = handle.context.capture.sensors.holder_status()
                rows_after_post = _sensor(client, handle)["rows"]
        finally:
            release.set()
            for worker in workers:
                worker.join(timeout=5)
            handle.uninstall_capture()

    assert status_after_open is not None
    assert status_after_open["checks"] == 2
    assert rows_after_open == []
    assert status_after_bg is not None
    assert status_after_bg["checks"] == 4
    assert rows_after_bg == []
    assert status_after_post is not None
    assert status_after_post["checks"] == 4
    assert rows_after_post == []
