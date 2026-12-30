"""One total time limit for each OSV and EPSS request, and what that limit leaves as it was.

The servers are real loopback sockets, because urllib's redirect, proxy and TLS behaviour is what is under test.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.vulns import deadline as deadline_module
from sharpit.engine.collectors.vulns import provider_transport
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.osv import ADVISORY_MAX_BYTES, OsvClient, OsvError
from sharpit.engine.collectors.vulns.osv_provider import OsvVulnerabilityProvider
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.singleflight import SingleFlight
from sharpit.settings import SharpitSettings
from vulns.loopback import CHUNKED, Answer, Serve, flood, peak, reply
from vulns.tlscert import dns_name, write_certificate

WIDGET = Package("widget", "1.0.0", None)
CVE = "CVE-2024-1001"
LIMIT = 0.3  # seconds for one stalled-socket test
BUDGET = 5.0  # generous real budget; an injected clock expires it deterministically during the slow phase
ENDED = 1.0  # a request bounded by the limit has ended by then, also on a loaded machine
ADVISORY = {
    "id": "V-1",
    "aliases": [CVE],
    "database_specific": {"severity": "HIGH"},
    "affected": [{"package": {"ecosystem": "PyPI", "name": "widget"}, "versions": ["1.0.0"]}],
}
SCORES = {"data": [{"cve": CVE, "epss": "0.5", "percentile": "0.9"}]}
DONE = "Scan completed against OSV.dev"
CUT = "the scan deadline was reached"


@pytest.fixture(autouse=True)
def no_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def raw(document: object, status: str = "200 OK", *headers: str) -> bytes:
    body = json.dumps(document).encode()
    lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", *headers]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


class _Clock:
    """Real monotonic time plus test-controlled jumps for ``provider_transport`` and ``ScanDeadline``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._real = time.monotonic
        self._offset = 0.0
        monkeypatch.setattr(provider_transport, "time", SimpleNamespace(monotonic=self))
        monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=self))

    def __call__(self) -> float:
        return self._real() + self._offset

    def advance(self, seconds: float) -> None:
        self._offset += seconds


def trickled(
    before: bytes,
    after_expiry: bytes,
    rest: bytes,
    clock: _Clock,
    done: threading.Event,
    *,
    advance: float = BUDGET + 1.0,
    hold: float = 0.25,
) -> Answer:
    """Send ``before``, advance ``clock`` by ``advance``, send ``after_expiry`` (still incomplete), then finish.

    ``after_expiry`` wakes any read already blocked on the socket while keeping the message incomplete, so the next read
    is guaranteed to observe the expired clock. Without the time limit, ``rest`` arrives well inside ``BUDGET``.
    """

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(before)
        handler.wfile.flush()
        clock.advance(advance)
        handler.wfile.write(after_expiry)
        handler.wfile.flush()
        if not done.wait(hold):
            handler.wfile.write(rest)
            handler.wfile.flush()

    return answer


def slowly(
    document: object, clock: _Clock, done: threading.Event, *, advance: float = BUDGET + 1.0, hold: float = 0.25
) -> Answer:
    """A valid answer whose headers outlive ``BUDGET`` on ``clock`` while staying well inside it in real time."""
    head, separator, body = raw(document).partition(b"\r\n\r\n")
    first_line, _, rest_headers = head.partition(b"\r\n")
    return trickled(
        first_line + b"\r\n",
        b"X-Slow: 1\r\n",
        rest_headers + separator + body,
        clock,
        done,
        advance=advance,
        hold=hold,
    )


def outcome(call: Callable[[], object]) -> str:
    try:
        return repr(call())
    except OsvError as error:
        return str(error)


def timed(call: Callable[[], object]) -> tuple[str, float]:
    started = time.monotonic()
    result = outcome(call)
    return result, time.monotonic() - started


def advisory(base_uri: str, timeout: float = 5.0) -> str:
    return outcome(lambda: OsvClient(base_uri, timeout).vuln("V-1"))


# --- the limit -------------------------------------------------------------------------------------------------------


# derived: BootUI ScanDeadline.sendBounded (the whole exchange has one limit)
def test_osv_headers_that_keep_coming_end_with_the_request_limit(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    server = serve(slowly(ADVISORY, clock, done))
    try:
        result, elapsed = timed(lambda: OsvClient(server.base_uri, BUDGET).vuln("V-1"))
    finally:
        done.set()
    assert result == "OSV advisory V-1 failed (TimeoutError)"
    assert elapsed < ENDED


def test_an_osv_body_slower_than_the_request_limit_fails(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    head, separator, body = raw(ADVISORY).partition(b"\r\n\r\n")
    server = serve(trickled(head + separator + body[:1], body[1:2], body[2:], clock, done))
    try:
        result, elapsed = timed(lambda: OsvClient(server.base_uri, BUDGET).vuln("V-1"))
    finally:
        done.set()
    assert result == "OSV advisory V-1 failed (TimeoutError)"
    assert elapsed < ENDED


def test_epss_headers_that_keep_coming_end_with_the_request_limit(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    server = serve(slowly(SCORES, clock, done))
    try:
        result, elapsed = timed(lambda: EpssClient(server.base_uri, BUDGET).scores([CVE]).failed)
    finally:
        done.set()
    assert result == "True"
    assert elapsed < ENDED


def hops(clock: _Clock, done: threading.Event) -> Answer:
    """Two hops that each use ``0.6 * BUDGET`` on ``clock``: together past ``BUDGET``, each alone well inside it."""
    second_hop = slowly(ADVISORY, clock, done, advance=BUDGET * 0.6)

    def answer(handler: BaseHTTPRequestHandler) -> None:
        if "hop=1" in handler.path:
            second_hop(handler)
        else:
            clock.advance(BUDGET * 0.6)
            handler.wfile.write(raw("", "302 Found", "Location: /v1/vulns/V-1?hop=1"))

    return answer


def test_a_redirect_does_not_restart_the_limit(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    server = serve(hops(clock, done))
    try:
        result, elapsed = timed(lambda: OsvClient(server.base_uri, BUDGET).vuln("V-1"))
    finally:
        done.set()
    assert result == "OSV advisory V-1 failed (TimeoutError)"
    assert elapsed < ENDED


def test_a_proxy_that_answers_connect_slowly_ends_with_the_request_limit(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    proxy = serve(
        trickled(b"HTTP/1.1 200 Connection established\r\n", b"X-Slow: 1\r\n", b"\r\n", clock, done, hold=1.5)
    )
    monkeypatch.setenv("HTTPS_PROXY", proxy.base_uri)
    try:
        result, elapsed = timed(lambda: OsvClient("https://osv.test", BUDGET).vuln("V-1"))
    finally:
        done.set()
    assert result == "OSV advisory V-1 failed (URLError)"
    assert elapsed < ENDED


# --- a scan ends with its deadline -----------------------------------------------------------------------------------


def osv_and_epss(slow: str, clock: _Clock, done: threading.Event) -> Answer:
    """OSV and EPSS on one server; only the ``slow`` phase expires ``clock``."""
    documents = {
        "query": {"results": [{"vulns": [{"id": "V-1"}]}]},
        "advisory": ADVISORY,
        "epss": SCORES,
    }

    def answer(handler: BaseHTTPRequestHandler) -> None:
        phase = "query" if "querybatch" in handler.path else "epss" if "epss" in handler.path else "advisory"
        if phase == slow:
            slowly(documents[phase], clock, done, hold=1.5)(handler)
        else:
            handler.wfile.write(raw(documents[phase]))

    return answer


@pytest.mark.parametrize(
    ("slow", "message"),
    [
        ("query", f"{DONE}, but {CUT}; 1 package query was not completed."),
        ("advisory", f"{DONE}, but {CUT}; 1 advisory fetch failed."),
        (
            "epss",
            f"{DONE}, but {CUT}. EPSS: 0 of 1 requested CVEs have scores; enrichment was incomplete or unavailable.",
        ),
    ],
    ids=["query", "advisory", "epss"],
)
def test_a_scan_ends_with_its_deadline(
    slow: str, message: str, serve: Serve, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, done = _Clock(monkeypatch), threading.Event()
    server = serve(osv_and_epss(slow, clock, done))
    flight = SingleFlight()
    service = VulnerabilityService(
        SharpitSettings(vulnerabilities_scan_timeout=BUDGET, vulnerabilities_epss_enabled=True),
        OsvVulnerabilityProvider(OsvClient(server.base_uri, BUDGET * 2)),
        EpssClient(server.base_uri, BUDGET * 2),
        lambda: [WIDGET],
        DismissalStore(tmp_state_dir),
        flight,
    )
    try:
        started = time.monotonic()
        scan = service.scan()["scan"]
        elapsed = time.monotonic() - started
    finally:
        done.set()
    assert elapsed < LIMIT + 1.0
    assert [thread for thread in threading.enumerate() if thread.name.startswith("sharpit-vulns")] == []
    assert flight.active == ""
    assert (scan["status"], scan["message"]) == ("PARTIAL", message)


# --- what stays as it was --------------------------------------------------------------------------------------------


def test_an_http_proxy_is_used(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = serve(reply(json.dumps(ADVISORY).encode()))
    monkeypatch.setenv("HTTP_PROXY", proxy.base_uri)
    assert advisory("http://osv.test") == repr(ADVISORY)
    assert [path for _method, path, _headers, _body in proxy.requests] == ["http://osv.test/v1/vulns/V-1"]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return write_certificate(tmp_path_factory.mktemp("tls"), dns_name("osv.test"))


def tunnel(certificate: tuple[Path, Path]) -> Answer:
    """A proxy that accepts CONNECT and answers the request inside the TLS tunnel itself."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        with context.wrap_socket(handler.connection, server_side=True) as inner:
            inner.recv(65536)
            inner.sendall(raw(ADVISORY))

    return answer


def test_an_https_proxy_is_used_and_the_server_behind_it_is_verified(
    certificate: tuple[Path, Path], serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = serve(tunnel(certificate))
    monkeypatch.setenv("HTTPS_PROXY", proxy.base_uri)
    untrusted = advisory("https://osv.test")
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    assert untrusted == "OSV advisory V-1 failed (URLError)"
    assert advisory("https://osv.test") == repr(ADVISORY)
    assert {(method, path) for method, path, _headers, _body in proxy.requests} == {("CONNECT", "osv.test:443")}


def test_a_proxy_that_refuses_connect_keeps_its_message(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", serve(reply(b"", 403)).base_uri)
    assert advisory("https://osv.test") == "OSV advisory V-1 failed (URLError)"


def test_the_hosts_default_tls_context_is_used(
    certificate: tuple[Path, Path], serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(reply(json.dumps(ADVISORY).encode()), certificate)
    refused = advisory(server.base_uri)
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    assert refused == "OSV advisory V-1 failed (URLError)"
    assert advisory(server.base_uri) == repr(ADVISORY)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_to_another_server_is_followed(status: int, serve: Serve) -> None:
    second = serve(reply(json.dumps(ADVISORY).encode()))
    first = serve(reply(b"moved", status, Location=f"{second.base_uri}/mirror"))
    assert advisory(first.base_uri) == repr(ADVISORY)
    assert [path for _method, path, _headers, _body in second.requests] == ["/mirror"]


def test_a_redirect_loop_keeps_its_message(serve: Serve) -> None:
    server = serve(reply(b"", 302, Location="/v1/vulns/V-1"))
    assert advisory(server.base_uri) == "OSV advisory V-1 returned HTTP 302"
    assert len(server.requests) == urllib.request.HTTPRedirectHandler.max_repeats + 1


def test_a_redirected_query_keeps_its_message(serve: Serve) -> None:
    server = serve(reply(b"", 307, Location="/elsewhere"))
    result = outcome(lambda: OsvClient(server.base_uri, 5.0).querybatch([WIDGET]))
    assert result == "OSV query returned HTTP 307"


def test_an_error_status_keeps_its_message(serve: Serve) -> None:
    assert advisory(serve(reply(b"{}", 503)).base_uri) == "OSV advisory V-1 returned HTTP 503"


def test_a_broken_status_line_keeps_its_message(serve: Serve) -> None:
    server = serve(lambda handler: handler.wfile.write(b"nonsense\r\n\r\n"))
    assert advisory(server.base_uri) == "OSV advisory V-1 failed (BadStatusLine)"


def test_a_stalled_answer_keeps_its_message(serve: Serve) -> None:
    server = serve(lambda _handler: time.sleep(LIMIT * 2))
    assert advisory(server.base_uri, LIMIT) == "OSV advisory V-1 failed (TimeoutError)"


def test_a_stalled_tls_handshake_keeps_its_message() -> None:
    with closing(socket.create_server(("127.0.0.1", 0))) as silent:
        result = advisory(f"https://127.0.0.1:{silent.getsockname()[1]}", LIMIT)
    assert result == "OSV advisory V-1 failed (URLError)"


def test_the_body_limit_is_exact(serve: Serve) -> None:
    padding = ADVISORY_MAX_BYTES - len(b'{"id": ""}')
    at_the_limit = serve(reply(b'{"id": "%s"}' % (b"x" * padding)))
    over = serve(reply(b'{"id": "%s"}' % (b"x" * (padding + 1))))
    assert advisory(at_the_limit.base_uri).startswith("{'id': 'xxx")
    assert advisory(over.base_uri) == f"Response body exceeds {ADVISORY_MAX_BYTES} bytes"


def test_the_hosts_http_debug_mode_prints_and_the_request_works(
    serve: Serve, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)
    assert advisory(serve(reply(json.dumps(ADVISORY).encode())).base_uri) == repr(ADVISORY)
    assert "send: b'GET /v1/vulns/V-1" in capsys.readouterr().out


def test_the_hosts_response_class_is_used(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    class Counted(http.client.HTTPResponse):
        def begin(self) -> None:
            super().begin()
            seen.append(self.status)

    monkeypatch.setattr(http.client.HTTPConnection, "response_class", Counted)
    assert advisory(serve(reply(json.dumps(ADVISORY).encode())).base_uri) == repr(ADVISORY)
    assert seen == [200]


def test_an_opener_the_host_installed_is_neither_used_nor_changed(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = urllib.request.OpenerDirector()
    monkeypatch.setattr(urllib.request, "_opener", installed)
    assert advisory(serve(reply(json.dumps(ADVISORY).encode())).base_uri) == repr(ADVISORY)
    assert urllib.request._opener is installed  # type: ignore[attr-defined]  # noqa: SLF001
    assert installed.handlers == []  # type: ignore[attr-defined]


def test_a_failed_request_leaves_no_open_socket_behind_its_error(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    sockets: list[socket.socket] = []
    connect = socket.create_connection

    def spy(*args: Any, **kwargs: Any) -> socket.socket:
        sockets.append(connect(*args, **kwargs))
        return sockets[-1]

    monkeypatch.setattr(socket, "create_connection", spy)
    server = serve(lambda _handler: time.sleep(LIMIT * 2))
    held: list[OsvError] = []  # the error, its cause and their frames stay alive
    try:
        OsvClient(server.base_uri, LIMIT).vuln("V-1")
    except OsvError as error:
        held.append(error)
    assert len(held) == 1
    assert [sock.fileno() for sock in sockets] == [-1]


# --- memory ----------------------------------------------------------------------------------------------------------

MOVED = b"HTTP/1.1 302 Found\r\nLocation: /\r\n\r\n"


@pytest.mark.parametrize("head", [CHUNKED + b"-1\r\n", MOVED], ids=["chunk-size", "redirect"])
@pytest.mark.parametrize("client", ["osv", "epss"])
def test_an_endless_answer_is_not_held_in_memory(client: str, head: bytes, serve: Serve) -> None:
    base_uri = serve(flood(head)).base_uri
    calls: dict[str, Callable[[], object]] = {
        "osv": lambda: advisory(base_uri),
        "epss": lambda: EpssClient(base_uri, 5.0).scores([CVE]),
    }
    assert peak(calls[client]) < 3 * ADVISORY_MAX_BYTES  # the parts, the joined body and one read
