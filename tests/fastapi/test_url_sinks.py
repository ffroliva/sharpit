"""End-to-end outbound-URL security sinks over FastAPI and local 127.0.0.1 HTTP servers (L3.10 Part B)."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import functools
import http.client
import http.server
import inspect
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import textwrap
import threading
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.conftest import SideEffectGuard
from tests.host_secrets import CASE_BOUND, HOST_SECRETS, PLACES

from fastapi import BackgroundTasks, Depends, FastAPI
from sharpit import install

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
SEEN_ONCE = " Seen in one request so far."
LATER = "http://later.invalid"
SAID = (
    "body chunk shaped like an HTTP/1.x request line",
    "http.client, urllib3, and requests are seen only after they connect, so a host that does not resolve gives no row",
    "httpx, httpx2, and aiohttp are seen before they connect, from the first request after their import",
    "httpx and httpx2 with the URL a call starts with, not one a redirect leads to",
    "a call the application makes to itself in process (ASGITransport) is listed too",
    "are compared only as rewritten, so a value such as ../admin gives no row there",
    "a host that holds a secret is hidden, except a JWT or a Google API key (AIza)",
)
ROOT = Path(__file__).resolve().parents[2]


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


_SHUTDOWN_POLL_INTERVAL = 0.01


@contextlib.contextmanager
def _local_server() -> Iterator[tuple[str, list[bytes], list[str]]]:
    bodies: list[bytes] = []
    paths: list[str] = []

    class Handler(_RecordingHandler):
        received_bodies = bodies
        received_paths = paths

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": _SHUTDOWN_POLL_INTERVAL}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", bodies, paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def _shared_local_server() -> Iterator[tuple[str, list[bytes], list[str]]]:
    with _local_server() as server:
        yield server


@pytest.fixture
def local_server(_shared_local_server: tuple[str, list[bytes], list[str]]) -> tuple[str, list[bytes], list[str]]:
    base, bodies, paths = _shared_local_server
    bodies.clear()
    paths.clear()
    return base, bodies, paths


def _closed_port_base() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    return f"http://{host}:{port}"


@pytest.fixture
def live_audit(recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    def fire(event: str, *args: Any) -> None:
        for hook in recorded_audit_hook:
            hook(event, args)

    monkeypatch.setattr(sys, "audit", fire)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    return recorded_audit_hook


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


def test_b5_one_urlopen_produces_one_row_and_unsent_request_is_checked(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base, _bodies, paths = local_server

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
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    urllib3 = pytest.importorskip("urllib3")
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path, expose_values="FULL", mask_secrets=False)
    host_port_secret = "pa%3Assword9"
    base, _bodies, _paths = local_server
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


def test_b1_generator_and_file_like_bodies_reach_server_unchanged(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path)
    base, bodies, _paths = local_server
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


def test_numeric_url_value_waits_for_confirmation_across_two_requests(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base, _bodies, _paths = local_server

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


def test_every_surface_says_how_far_each_client_is_seen(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    call = {"name": "get_side_effects", "arguments": {}}
    try:
        with _client(app) as client:
            report = client.get(f"{API}/side-effects").json()
            sensor = _sensor(client, handle)
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            mcp = client.post(f"{API}/mcp", json=message).json()["result"]["structuredContent"]
    finally:
        handle.uninstall_capture()

    for limitations in (report["limitations"], sensor["limitations"], mcp["limitations"]):
        line = next(line for line in limitations if line.startswith("Security sinks:"))
        for said in SAID:
            assert said in line
        assert not any("not observed" in line or "not httpx" in line for line in limitations)
    assert "; outbound URLs of httpx.Client; outbound URLs of httpx.AsyncClient;" in sensor["sensor"]["reason"]


@pytest.mark.parametrize(
    ("path", "said"),
    [
        ("docs/decisions/003-request-values-in-memory.md", "so a value such as `../admin` gives no row there"),
        ("docs/decisions/003-request-values-in-memory.md", "are not recognized in a host written in small letters"),
        (
            "skills/sharpit/references/playbooks/security-review.md",
            "A value with `../` that reaches a URL gives no row through `requests` or `urllib3`",
        ),
    ],
)
def test_the_documents_say_which_urls_a_rewritten_value_is_missed_in(path: str, said: str) -> None:
    text = " ".join((ROOT / path).read_text(encoding="utf-8").split())
    assert said in text


@pytest.mark.parametrize("name", ["requests", "urllib3"])
def test_requests_and_urllib3_resolve_a_path_before_it_is_compared(
    tmp_path: Path, live_audit: list[Any], name: str, local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    library = pytest.importorskip(name)
    app, handle = _setup(tmp_path)
    get = library.PoolManager().urlopen if name == "urllib3" else library.request
    base, _bodies, paths = local_server

    @app.get("/fetch")
    def fetch(q: str) -> str:
        get("GET", f"{base}/p/{q}")
        return "ok"

    try:
        with _client(app) as client:
            client.get("/fetch", params={"q": "../admin"})
            client.get("/fetch", params={"q": "alice-smith"})
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert paths == ["/admin", "/p/alice-smith"]
    assert [row["target"] for row in rows] == [f"{base}/p/{{q}}"]


def test_url_sink_reads_have_no_side_effects(
    live_audit: list[Any], no_side_effects: SideEffectGuard, local_server: tuple[str, list[bytes], list[str]]
) -> None:
    import jinja2.environment  # noqa: F401 - the sensor watches it, so shutdown releases a monitoring tool id

    del live_audit
    app, handle = _setup(no_side_effects.state_dir.parent, state_dir=str(no_side_effects.state_dir))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base, _bodies, _paths = local_server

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
            no_side_effects.finish()
    finally:
        handle.uninstall_capture()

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
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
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


def test_b6_internal_osv_and_epss_sends_are_never_checked(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    from sharpit.engine.collectors.vulns.epss import EpssClient
    from sharpit.engine.collectors.vulns.osv import OsvClient

    app, handle = _setup(tmp_path)
    plain_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base, _bodies, paths = local_server

    @app.get("/internal-calls")
    def run_internal_calls(q: str) -> str:
        OsvClient(base_uri=f"{base}/osv/", timeout=5.0, opener=plain_opener).vuln(q)
        EpssClient(base_uri=f"{base}/epss/", timeout=5.0, opener=plain_opener).scores([q])
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/internal-calls?q=CVE-2025-99999").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()

    assert len(paths) == 2
    assert rows == []


REFUSED_WITHIN = 0.25  # s: Linux refuses at once; Windows retries a closed port for 2 s, so there the client gives up


def test_b11_refused_connection_checks_urllib_but_not_requests(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    requests = pytest.importorskip("requests")
    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    closed_base = _closed_port_base()

    @app.get("/refused-urllib")
    def refused_urllib(q: str) -> str:
        with contextlib.suppress(Exception):
            opener.open(f"{closed_base}/u/{q}", timeout=REFUSED_WITHIN)
        return "ok"

    @app.get("/refused-requests")
    def refused_requests(q: str) -> str:
        session = requests.Session()
        session.trust_env = False
        try:
            with contextlib.suppress(Exception):
                session.get(f"{closed_base}/r/{q}", timeout=REFUSED_WITHIN)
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


def test_b6_osv_and_epss_with_redirect_and_error_produce_no_rows(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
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

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectAndErrorHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": _SHUTDOWN_POLL_INTERVAL}, daemon=True
    )
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"

    app, handle = _setup(tmp_path)
    plain_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    try:

        @app.get("/internal-edge")
        def run_edge(q: str) -> str:
            osv = OsvClient(base_uri=f"{base}/redirect/", timeout=5.0, opener=plain_opener)
            osv.vuln(q)
            with contextlib.suppress(OsvError):
                OsvClient(base_uri=f"{base}/error/", timeout=5.0, opener=plain_opener).vuln(q)
            EpssClient(base_uri=f"{base}/redirect/", timeout=5.0, opener=plain_opener).scores([q])
            EpssClient(base_uri=f"{base}/error/", timeout=5.0, opener=plain_opener).scores([q])
            return "ok"

        with _client(app) as client:
            assert client.get("/internal-edge?q=CVE-2025-88888").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert rows == []


def test_handed_off_url_checked_while_open_not_after_finish(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    del live_audit
    import asyncio

    app, handle = _setup(tmp_path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    release = threading.Event()
    done = threading.Event()
    workers: list[threading.Thread] = []
    base, _bodies, _paths = local_server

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


# --- httpx, watched by name: it raises no audit event that names a URL --------------------------------------------


async def _get_async(url: str, **options: Any) -> None:
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        await client.get(url, **options)


async def _stream_async(url: str) -> None:
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client, client.stream("GET", url) as answer:
        await answer.aread()


def _get_client(url: str) -> None:
    with httpx.Client(trust_env=False, timeout=5) as client:
        client.get(url)


HTTPX_CALLS: dict[str, Any] = {
    "get": lambda url: httpx.get(url, trust_env=False, timeout=5),
    "client": _get_client,
    "async": _get_async,
    "async-stream": _stream_async,
}


async def _make(call: Any, url: str) -> None:
    with contextlib.suppress(httpx.ConnectError):
        if (sent := call(url)) is not None and inspect.isawaitable(sent):
            await sent


@pytest.mark.parametrize("answers", [True, False], ids=["reachable", "unresolved"])
@pytest.mark.parametrize("call", HTTPX_CALLS)
def test_a_request_value_in_an_httpx_url_gives_one_row(
    tmp_path: Path,
    live_audit: list[Any],
    call: str,
    answers: bool,
    local_server: tuple[str, list[bytes], list[str]],
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    local, _bodies, paths = local_server
    base = local if answers else "http://probe.invalid"

    @app.get("/fetch")
    async def fetch(q: str) -> str:
        await _make(HTTPX_CALLS[call], f"{base}/items/{q}/42?token=held-back&search={q}#frag")
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/fetch?q=alice-smith").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()

    assert len(paths) == answers
    assert [(row["kind"], row["target"], row["parameter"], row["count"]) for row in rows] == [
        ("outbound URL", f"{base}/items/{{q}}/{{id}}?token&search", "q", 1)
    ]


def _dependency_fetch(q: str) -> None:
    with contextlib.suppress(httpx.ConnectError):
        httpx.get(f"http://probe.invalid/{q}", trust_env=False)


def test_httpx_in_a_dependency_and_a_sync_endpoint_gives_rows(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    @app.get("/dependency", dependencies=[Depends(_dependency_fetch)])
    async def dependency() -> str:
        return "ok"

    @app.get("/sync/{q}")
    def sync(q: str) -> str:
        _dependency_fetch(q)
        return "ok"

    try:
        with _client(app) as client:
            client.get("/dependency?q=alice-smith")
            client.get("/sync/carol-jones")
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert {(row["attribution"], row["target"]) for row in rows} == {
        ("GET /dependency", "http://probe.invalid/{q}"),
        ("GET /sync/{q}", "http://probe.invalid/{q}"),
    }


def test_an_httpx_redirect_to_the_same_url_gives_one_row(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": str(request.url)}) if len(seen) == 1 else httpx.Response(200)

    @app.get("/fetch")
    def fetch(q: str) -> str:
        with httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True) as client:
            client.get(f"http://up.invalid/{q}")
        return "ok"

    try:
        with _client(app) as client:
            client.get("/fetch?q=alice-smith")
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert seen == ["http://up.invalid/alice-smith"] * 2
    assert [(row["target"], row["count"]) for row in rows] == [("http://up.invalid/{q}", 1)]


def test_a_later_httpx_redirect_hop_is_not_seen(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    def answer(request: httpx.Request) -> httpx.Response:
        later = request.url.host == "later.invalid"
        return httpx.Response(200) if later else httpx.Response(302, headers={"Location": LATER + request.url.path})

    @app.get("/fetch")
    def fetch(q: str) -> str:
        with httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True) as client:
            return str(client.get(f"http://up.invalid/{q}").url)

    try:
        with _client(app) as client:
            reached = client.get("/fetch?q=alice-smith").json()
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert reached == "http://later.invalid/alice-smith"
    assert [row["target"] for row in rows] == ["http://up.invalid/{q}"]


ONE_CALL = ["urllib", "http.client", "requests", "urllib3", "httpx"]


@pytest.mark.parametrize("name", ONE_CALL)
def test_one_call_that_connects_and_sends_gives_one_row(
    tmp_path: Path, live_audit: list[Any], name: str, local_server: tuple[str, list[bytes], list[str]]
) -> None:
    events: list[str] = []
    live_audit.append(lambda event, _args: events.append(event))
    app, handle = _setup(tmp_path)

    def request(url: str) -> None:
        host, _, path = url.removeprefix("http://").partition("/")
        if name == "urllib":
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5).close()
        elif name == "http.client":
            with contextlib.closing(http.client.HTTPConnection(host, timeout=5)) as connection:
                connection.request("GET", f"/{path}")
                connection.getresponse().read()
        elif name == "requests":
            with pytest.importorskip("requests").Session() as session:
                session.trust_env = False
                session.get(url, timeout=5)
        elif name == "urllib3":
            pytest.importorskip("urllib3").PoolManager().request("GET", url, timeout=5)
        else:
            httpx.get(url, trust_env=False)

    base, _bodies, _paths = local_server

    @app.get("/fetch")
    def fetch(q: str) -> str:
        request(f"{base}/items/{q}?k={q}")
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/fetch?q=alice-smith").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    connects = [event for event in events if event in ("http.client.connect", "http.client.send")]
    assert connects == ([] if name == "httpx" else ["http.client.connect", "http.client.send"])
    assert [(row["target"], row["count"]) for row in rows] == [(f"{base}/items/{{q}}?k", 1)]


def test_concurrent_httpx_sends_keep_their_own_request(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path)
    both_sending = asyncio.Barrier(2)

    async def answer(_request: httpx.Request) -> httpx.Response:
        await both_sending.wait()  # neither send ends before the other one has begun
        return httpx.Response(200)

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://up.invalid")

    @app.get("/first")
    async def first(one: str) -> int:
        return (await upstream.get("/a", params={"k": one})).status_code

    @app.get("/second")
    async def second(two: str) -> int:
        return (await upstream.get(f"/b/{two}")).status_code

    async def both() -> list[int]:
        transport = httpx.ASGITransport(app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as host:
            sent = asyncio.gather(host.get("/first?one=alice-smith"), host.get("/second?two=carol-jones"))
            return [answered.status_code for answered in await asyncio.wait_for(sent, 10)]

    try:
        statuses = asyncio.run(both())
        rows = _sensor(_client(app), handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert statuses == [200, 200]
    assert {(row["attribution"], row["target"], row["parameter"], row["count"]) for row in rows} == {
        ("GET /first", "http://up.invalid/a?k", "one", 1),
        ("GET /second", "http://up.invalid/b/{two}", "two", 1),
    }


def test_httpx_work_the_endpoint_hands_to_a_task_is_checked_but_gives_no_row(
    tmp_path: Path, live_audit: list[Any]
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    @app.get("/tasks")
    async def tasks(q: str) -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as client:
            await asyncio.gather(client.get(f"http://up.invalid/a/{q}"), client.get(f"http://up.invalid/b/{q}"))
        return "ok"

    try:
        with _client(app) as client:
            client.get("/tasks?q=alice-smith")
            checks = handle.context.capture.sensors.holder_status()["checks"]
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert checks == 2
    assert rows == []


def test_test_clients_and_the_probe_give_no_row_and_a_call_to_itself_does(
    tmp_path: Path, live_audit: list[Any]
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    @app.get("/plain")
    async def plain(q: str) -> str:
        return q

    @app.get("/itself")
    async def itself(q: str) -> int:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://itself.invalid") as client:
            return (await client.get("/plain", params={"q": q})).status_code

    try:
        with _client(app) as client:
            client.get("/plain?q=alice-smith")
            probe = {"method": "GET", "path": "/plain?q=alice-smith"}
            probed = client.post(f"{API}/http-probe", json=probe, headers={"Origin": "http://localhost"})
            quiet = _sensor(client, handle)["rows"]
            client.get("/itself?q=carol-jones")
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert probed.json()["status"] == 200
    assert quiet == []
    assert [(row["attribution"], row["target"]) for row in rows] == [("GET /itself", "http://itself.invalid/plain?q")]


def test_userinfo_and_query_secrets_of_an_httpx_url_reach_no_output(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    app, handle = _setup(tmp_path, expose_values="FULL", mask_secrets=False, cli_enabled="ON")
    user, password, key = (f"{name}-{secrets.token_hex(8)}" for name in ("user", "word", "key"))

    @app.get("/fetch")
    def fetch(q: str) -> str:
        with contextlib.suppress(httpx.ConnectError):
            url = f"http://{user}:{password}@probe.invalid/{q};sid={key}?api_key={key}&next={q}"
            httpx.get(url, trust_env=False, auth=(user, password))
        return "ok"

    call = {"name": "get_side_effects", "arguments": {"query": "security-sinks", "limit": 100}}
    try:
        with _client(app) as client:
            client.get("/fetch?q=alice-smith")
            sensor = _sensor(client, handle)
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            surfaces = {
                "sensor": json.dumps(sensor),
                "report": client.get(f"{API}/side-effects").text,
                "mcp": client.post(f"{API}/mcp", json=message).text,
                "cli": client.post(f"{API}/cli/tools/get_side_effects", json=call["arguments"]).text,
                "journal": json.dumps(handle.context.capture.journal.records("security-sinks")),
            }
    finally:
        handle.uninstall_capture()
    target = "http://probe.invalid/{q};sid=******?api_key&next"
    assert [row["target"] for row in sensor["rows"]] == [target]
    assert [name for name, text in surfaces.items() if target not in text and name != "report"] == []
    held = (user, password, key, "alice-smith")
    assert [(name, value) for name, text in surfaces.items() for value in held if value in text] == []


def test_aiohttp_urls_give_one_row_a_hop(
    tmp_path: Path, live_audit: list[Any], local_server: tuple[str, list[bytes], list[str]]
) -> None:
    """Runs where aiohttp is installed; ``tests/engine/sensors/test_url_clients.py`` covers the same path without it."""
    del live_audit
    aiohttp = pytest.importorskip("aiohttp")
    app, handle = _setup(tmp_path)
    base, _bodies, paths = local_server

    @app.get("/fetch")
    async def fetch(q: str) -> str:
        async with aiohttp.ClientSession(base_url=base) as session:
            await (await session.get(f"/items/{q}", params={"k": q})).read()
        async with aiohttp.ClientSession() as session:
            with contextlib.suppress(aiohttp.ClientConnectorError):
                await session.get(f"http://us:held-back@probe.invalid/{q}")
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/fetch?q=alice-smith").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert paths == ["/items/alice-smith?k=alice-smith"]
    assert {(row["target"], row["count"]) for row in rows} == {
        (f"{base}/items/{{q}}?k", 1),
        ("http://probe.invalid/{q}", 1),
    }


class _NoHost:
    """An aiohttp resolver for which no host resolves, so that no name leaves the machine."""

    async def resolve(self, host: str, port: int = 0, family: int = 0) -> list[Any]:
        raise OSError(f"no address for port {port}, family {family}, {len(host)} letters")

    async def close(self) -> None: ...


async def _aiohttp_get(url: Any, **options: Any) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=_NoHost()), **options) as session:
        with contextlib.suppress(aiohttp.ClientConnectorError):
            await session.get(url)


async def _httpx_get(url: Any) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as client:
        await client.get(url)


async def _urllib_open(url: str) -> None:
    sys.audit("urllib.Request", url, None, {}, "GET")  # what ``urlopen`` raises before it connects


@functools.cache
def _tls() -> ssl.SSLContext:
    """One for every connection: a default one each reads the machine's certificate store, 0.1 s on Windows."""
    return ssl.create_default_context()


async def _http_client_send(url: str) -> None:
    host, _, target = url.removeprefix("https://").partition("/")
    connection = http.client.HTTPSConnection(host, context=_tls())
    sys.audit("http.client.send", connection, f"GET /{target} HTTP/1.1\r\n\r\n".encode())


HOST_CLIENTS = {"urllib": _urllib_open, "http.client": _http_client_send, "httpx": _httpx_get, "aiohttp": _aiohttp_get}
LOWER_CASE_CLIENTS = ("httpx", "aiohttp")


@pytest.mark.parametrize("exposure", ["MASKED", "FULL"])
@pytest.mark.parametrize("name", HOST_CLIENTS)
def test_a_secret_in_a_host_reaches_no_surface(tmp_path: Path, live_audit: list[Any], name: str, exposure: str) -> None:
    del live_audit
    if name == "aiohttp":
        pytest.importorskip("aiohttp")
    app, handle = _setup(tmp_path, expose_values=exposure, mask_secrets=exposure == "MASKED", cli_enabled="ON")
    shapes = [shape for shape in HOST_SECRETS if not (name in LOWER_CASE_CLIENTS and shape in CASE_BOUND)]
    hosts = [(shape, place.format(HOST_SECRETS[shape])) for shape in shapes for place in PLACES.values()]
    asked = iter(enumerate(host for _, host in hosts))

    @app.get("/fetch")
    async def fetch(q: str) -> str:
        position, host = next(asked)
        await HOST_CLIENTS[name](f"https://{host}/c{position}/{q}?k=v")
        return "ok"

    arguments = {"query": "security-sinks", "limit": 100}
    message = {"name": "get_side_effects", "arguments": arguments}
    try:
        with _client(app) as client:
            for _ in hosts:
                client.get("/fetch?q=alice-smith")
            _sensor(client, handle)
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": message}
            surfaces = {
                "sensor": client.get(f"{API}/side-effects/sensor?sensor=security-sinks&limit=200").text,
                "report": client.get(f"{API}/side-effects").text,
                "mcp": client.post(f"{API}/mcp", json=call).text,
                "cli": client.post(f"{API}/cli/tools/get_side_effects", json=arguments).text,
                "journal": json.dumps(handle.context.capture.journal.records("security-sinks")),
            }
    finally:
        handle.uninstall_capture()
    shown = {surface: text.lower() for surface, text in surfaces.items()}
    held = {(surface, shape) for surface, text in shown.items() for shape, host in hosts if host.lower() in text}
    missing = {
        (surface, shape)
        for surface in ("sensor", "mcp", "cli", "journal")
        for position, (shape, _) in enumerate(hosts)
        if f"https://******/c{position}/{{q}}?k" not in shown[surface]
    }
    assert held == set()
    assert missing == set()


# --- what a client makes of a URL, and the text it was given ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "url", "in_object"),  # in_object: whether a yarl URL still holds the value
    [
        ("../admin/users", "http://probe.invalid/p/../admin/users/z", False),
        ("b\u00fccher.invalid", "http://b\u00fccher.invalid/z", False),
        ("probe.invalid:80", "http://probe.invalid:80/z", True),
        ("Probe.Invalid", "http://Probe.Invalid/z", False),
    ],
    ids=["dot segments", "international host", "default port", "capitals"],
)
def test_aiohttp_is_compared_with_the_url_it_was_given(
    tmp_path: Path, live_audit: list[Any], value: str, url: str, in_object: bool
) -> None:
    del live_audit
    yarl = pytest.importorskip("yarl")
    pytest.importorskip("aiohttp")
    app, handle = _setup(tmp_path)

    @app.get("/text")
    async def text(q: str) -> None:
        await _aiohttp_get(url.replace(value, q))

    @app.get("/object")
    async def built(q: str) -> None:
        await _aiohttp_get(yarl.URL(url.replace(value, q)))

    try:
        with _client(app) as client:
            assert [client.get(path, params={"q": value}).status_code for path in ("/text", "/object")] == [200, 200]
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    target = "http://probe.invalid/p/{q}/z" if value.startswith("..") else "(text not kept)"
    asked = {"GET /text", "GET /object"} if in_object else {"GET /text"}
    assert {(row["attribution"], row["target"]) for row in rows} == {(route, target) for route in asked}


@pytest.mark.parametrize("make", [str, httpx.URL], ids=["text", "object"])
@pytest.mark.parametrize(
    ("path", "text_row", "object_row"),
    [
        ("/files/{token}/{q}", "/Geheim/{q}", "/Geheim/{q}"),
        ("/files/{q}/{token}", "/files/{q}/{token}", None),
    ],
    ids=["q stays", "q is removed"],
)
def test_httpx_shows_a_credential_value_it_rewrote(  # as SECURITY.md says
    tmp_path: Path, live_audit: list[Any], make: Any, path: str, text_row: str, object_row: str | None
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    @app.get("/fetch")
    async def fetch(q: str, token: str) -> None:
        await _httpx_get(make("http://probe.invalid" + path.format(q=q, token=token)))

    try:
        with _client(app) as client:
            client.get("/fetch", params={"q": "report", "token": "../Geheim"})
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    shown = text_row if make is str else object_row
    assert [row["target"] for row in rows] == ([] if shown is None else [f"http://probe.invalid{shown}"])


def test_a_long_credential_value_is_shown_in_the_url_row_of_another_parameter(
    tmp_path: Path, live_audit: list[Any]
) -> None:
    del live_audit
    app, handle = _setup(tmp_path)

    @app.get("/fetch")
    async def fetch(q: str, token: str) -> None:
        await _httpx_get(f"http://probe.invalid/{q}/{token}/end")

    try:
        with _client(app) as client:
            client.get("/fetch", params={"q": "wordword", "token": "plain-" * 50})
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert [row["target"].partition("-")[0] for row in rows] == ["http://probe.invalid/{q}/plain"]


def test_aiohttp_compares_a_relative_url_and_keeps_no_target(tmp_path: Path, live_audit: list[Any]) -> None:
    del live_audit
    pytest.importorskip("aiohttp")
    app, handle = _setup(tmp_path)

    @app.get("/fetch")
    async def fetch(q: str) -> None:
        await _aiohttp_get(f"{q}/z", base_url="http://probe.invalid/base/")

    try:
        with _client(app) as client:
            client.get("/fetch", params={"q": "../admin"})
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
    assert [(row["parameter"], row["target"], row["count"]) for row in rows] == [("q", "(text not kept)", 1)]


@pytest.mark.parametrize("value", ["Plain.word", "../Plain.word"], ids=["kept by the client", "resolved by the client"])
@pytest.mark.parametrize("name", ["httpx", "aiohttp"])
def test_a_credential_parameter_before_another_one_never_takes_or_hides_its_row(
    tmp_path: Path,
    live_audit: list[Any],
    name: str,
    value: str,
    local_server: tuple[str, list[bytes], list[str]],
) -> None:
    # adapted from: RequestValues.bridgeSensitiveName: the row must carry the name of the parameter it stands for
    del live_audit
    pytest.importorskip(name)
    send = _aiohttp_get if name == "aiohttp" else _httpx_get
    app, handle = _setup(tmp_path)
    base, _bodies, _paths = local_server

    @app.get("/fetch")
    async def fetch(token: str, q: str) -> str:
        await send(f"{base}/drop/../{token}/{q}")
        return "ok"

    try:
        with _client(app) as client:
            assert client.get(f"/fetch?token={value}&q=alice-smith").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()

    assert [(row["parameter"], row["count"]) for row in rows] == [("q", 1)]
    assert value not in json.dumps(rows)
    # a value the client rewrote is no longer the one held: what is left of it stays in the row of the other parameter
    assert ("Plain.word" in rows[0]["target"]) is value.startswith("../")


def test_local_http_server_is_reused_with_short_shutdown_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cost pin (TS-003, TS-004): share one local HTTP server per module with a short shutdown poll interval."""
    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    per_test_starts = sum(
        1
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("test_")
        and node.name != "test_local_http_server_is_reused_with_short_shutdown_poll"
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_local_server"
    )
    default_poll_threads = source.count("serve_forever," + " daemon=True)")

    seen_polls: list[float] = []
    original_serve = http.server.ThreadingHTTPServer.serve_forever
    sig = inspect.signature(original_serve)

    def spy_serve(self: http.server.ThreadingHTTPServer, *args: Any, **kwargs: Any) -> None:
        bound = sig.bind(self, *args, **kwargs)
        bound.apply_defaults()
        seen_polls.append(float(bound.arguments["poll_interval"]))
        original_serve(self, *args, **kwargs)

    monkeypatch.setattr(http.server.ThreadingHTTPServer, "serve_forever", spy_serve)
    with _local_server():
        pass

    assert per_test_starts == 0
    assert default_poll_threads == 0
    assert seen_polls != []
    assert max(seen_polls) <= 0.05
