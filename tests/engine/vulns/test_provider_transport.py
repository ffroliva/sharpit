"""The transport for provider requests that carry a credential: where it may go, and what it may say when it fails.

The servers are real loopback sockets, because urllib's redirect, proxy and TLS behaviour is what is under test.
"""

from __future__ import annotations

import gzip
import json
import pickle
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from tlscert import dns_name, ip_name, write_certificate

from conftest import SideEffectGuard
from sharpit.engine.capture.correlation import INTERNAL
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    parse_credentialed_base_uri,
)

WHAT = "Acme SCA query"
LIMIT = 1000
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")

Answer = Callable[[BaseHTTPRequestHandler], None]


@pytest.fixture
def token() -> str:
    return secrets.token_hex(24)


@pytest.fixture(autouse=True)
def no_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


class Server:
    """A loopback HTTP server that records what it receives and answers with ``answer``."""

    def __init__(self, answer: Answer, certificate: tuple[Path, Path] | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        recorded = self.requests

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                headers = {name.lower(): value for name, value in self.headers.items()}
                recorded.append((self.command, self.path, headers, body))
                answer(self)

            do_GET = do_PUT = do_POST = do_CONNECT = handle_any

            def log_message(self, format: str, *args: Any) -> None:
                return

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                return  # a client that gave up mid-answer is what the tests ask for

        self._server = Quiet(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        self.scheme = "http" if certificate is None else "https"
        if certificate is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*certificate)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()

    @property
    def base_uri(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)


@pytest.fixture
def serve() -> Iterator[Callable[..., Server]]:
    servers: list[Server] = []

    def start(answer: Answer, certificate: tuple[Path, Path] | None = None) -> Server:
        servers.append(Server(answer, certificate))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


def reply(body: bytes, status: int = 200, reason: str | None = None, **headers: str) -> Answer:
    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status, reason)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return answer


def drip(before: bytes, slow: bytes, seconds: float = 3.0) -> Answer:
    """A complete, valid answer whose ``slow`` part takes ``seconds`` in all, each byte well inside any timeout."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(before)
        for byte in slow:
            handler.wfile.write(bytes([byte]))
            handler.wfile.flush()
            time.sleep(seconds / len(slow))

    return answer


def closed_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def transport(base_uri: str, headers: dict[str, str] | None = None, seconds: float = 30.0) -> ProviderTransport:
    return ProviderTransport(base_uri, headers or {}, ScanDeadline(seconds))


def outcome(call: Callable[[], object]) -> tuple[str, int | None, str]:
    """``(kind, status, text)`` of a refusal, or ``("ok", None, value)``."""
    try:
        value = call()
    except ProviderHttpError as error:
        return error.kind, error.status, str(error)
    except Exception as error:  # an unexpected type is a wrong answer, not a crash of the test
        return type(error).__name__, None, str(error)
    return "ok", None, repr(value)


def get(client: ProviderTransport, path: str = "/api/items", max_bytes: int = LIMIT) -> tuple[str, int | None, str]:
    return outcome(lambda: client.get_json(path, None, max_bytes, WHAT))


# --- requests --------------------------------------------------------------------------------------------------------


# ported: VulnerabilityScanServiceTests.scoresCvssVectorsAndValidatesSafeBaseUris (the resolvePath half)
def test_get_sends_the_credential_below_the_base_path(serve: Callable[..., Server], token: str) -> None:
    server = serve(reply(b'{"items": [1]}'))
    client = transport(server.base_uri + "/platform/", {"X-Api-Key": token})
    answer = client.get_json("/api/v2/items", {"q": "a b&c", "page": 2}, LIMIT, WHAT)
    assert answer == {"items": [1]}
    method, path, headers, _body = server.requests[0]
    assert method == "GET"
    assert path == "/platform/api/v2/items?q=a%20b%26c&page=2"
    assert headers["x-api-key"] == token
    assert headers["accept"] == "application/json"


@pytest.mark.parametrize("method", ["PUT", "POST"])
def test_send_posts_json(method: str, serve: Callable[..., Server], token: str) -> None:
    server = serve(reply(b'{"token": "x"}'))
    client = transport(server.base_uri, {"Authorization": f"Bearer {token}"})
    answer = client.send_json(method, "/api/bom", {"name": "é"}, LIMIT, WHAT)
    assert answer == {"token": "x"}
    sent, path, headers, body = server.requests[0]
    assert (sent, path) == (method, "/api/bom")
    assert headers["authorization"] == f"Bearer {token}"
    assert headers["content-type"] == "application/json"
    assert json.loads(body) == {"name": "é"}


def test_a_list_is_returned_when_a_list_is_expected(serve: Callable[..., Server]) -> None:
    client = transport(serve(reply(b"[1, 2]")).base_uri)
    assert outcome(lambda: client.get_json("/x", None, LIMIT, WHAT, expect=list)) == ("ok", None, "[1, 2]")


def test_requests_are_marked_as_sharpits_own(serve: Callable[..., Server], monkeypatch: pytest.MonkeyPatch) -> None:
    server = serve(reply(b"{}"))
    marks: list[bool] = []
    connect = socket.create_connection

    def spy(*args: Any, **kwargs: Any) -> socket.socket:
        marks.append(INTERNAL.get())
        return connect(*args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", spy)
    get(transport(server.base_uri))
    assert marks == [True]


# --- where a credential may go ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_redirect_is_refused_and_its_target_receives_nothing(
    status: int, method: str, serve: Callable[..., Server], token: str
) -> None:
    second = serve(reply(b"{}"))
    first = serve(reply(b"{}", status, Location=f"{second.base_uri}/{token}"))
    client = transport(first.base_uri, {"X-Api-Key": token})
    result = get(client) if method == "GET" else outcome(lambda: client.send_json("POST", "/x", {}, LIMIT, WHAT))
    assert second.requests == []
    assert len(first.requests) == 1
    assert result == (
        "redirect",
        status,
        f"{WHAT} was redirected (HTTP {status}). sharpit does not follow a redirect with a credential: "
        "set the base URI to the final address.",
    )


@pytest.mark.parametrize("name", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"])
@pytest.mark.parametrize("no_proxy", ["", "other.internal"])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_proxy_variables_change_nothing(
    name: str, no_proxy: str, scheme: str, serve: Callable[..., Server], token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = serve(reply(b'{"from": "proxy"}'))
    for variable in {name, "HTTP_PROXY" if scheme == "http" else "HTTPS_PROXY"}:
        monkeypatch.setenv(variable, proxy.base_uri)
        monkeypatch.setenv(variable.lower(), proxy.base_uri)
    monkeypatch.setenv("NO_PROXY", no_proxy)
    target = serve(reply(b'{"from": "target"}'))
    result = get(transport(f"{scheme}://127.0.0.1:{target.port}", {"X-Api-Key": token}))
    assert proxy.requests == []
    assert result[0] == ("ok" if scheme == "http" else "tls")


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"])
def test_a_failed_connection_names_a_set_proxy_variable(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client = transport(f"https://127.0.0.1:{closed_port()}")
    unset = get(client)
    monkeypatch.setenv(name, "http://proxy-canary.internal:3128")
    text = f"{WHAT} failed: the server could not be reached."
    assert unset == ("connect", None, text)
    assert get(client) == (
        "connect",
        None,
        f"{text} A proxy variable is set, and sharpit does not use a proxy for requests with a credential.",
    )


@pytest.mark.parametrize(
    "path",
    [
        "",
        "api/items",
        "@evil.internal/x",
        "https://evil.internal/x",
        "//evil.internal/x",
        "/a/../b",
        "/a/%2E%2e/b",
        "/a/./b",
        "/a?b=1",
        "/a#b",
        "/a b",
        "/a\\b",
        "/a%zz",
        "/a\r\nX-Injected: 1",
        "/é",
    ],
)
def test_a_path_that_could_leave_the_base_uri_is_refused(path: str, serve: Callable[..., Server]) -> None:
    server = serve(reply(b"{}"))
    result = get(transport(server.base_uri + "/platform"), path)
    assert server.requests == []
    assert result == (
        "address",
        None,
        f"{WHAT} was not sent: its address is not below the configured base URI.",
    )


def _id(value: str | None) -> str:
    return ascii(value).replace("::", "..")  # "::" separates the parts of a node id


# ported: VulnerabilityScanServiceTests.scoresCvssVectorsAndValidatesSafeBaseUris (the parseSafeBaseUri half)
@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("https://iq.internal:8070/platform/", "https://iq.internal:8070/platform"),
        ("  https://iq.internal//  ", "https://iq.internal"),
        ("HTTPS://iq.internal", "https://iq.internal"),
        ("http://127.0.0.1:8081", "http://127.0.0.1:8081"),
        ("http://127.8.9.1/", "http://127.8.9.1"),
        ("http://[::1]:8081/api", "http://[::1]:8081/api"),
        ("http://localhost:8081", "http://localhost:8081"),
        ("http://LOCALHOST", "http://LOCALHOST"),
    ],
    ids=_id,
)
def test_a_base_uri_that_may_receive_a_credential(raw: str, parsed: str) -> None:
    assert parse_credentialed_base_uri(raw) == parsed


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "  ",
        "iq.internal",
        "ftp://iq.internal",
        "file:///etc/passwd",
        "https://",
        "https:///path",
        "https://user:pass@iq.internal",
        "https://user%40iq.internal",
        "https://iq.internal?key=1",
        "https://iq.internal?",
        "https://iq.internal#top",
        "https://iq. internal",
        "https://iq.internal/a\tb",
        "https://iq.internal/a\nb",
        "https://iq.internal/\x7f",
        "https://iq.internal/\x85a",
        "https://iq.internal:port",
        "https://iq.internal:70000",
        "https://[::1",
        "http://iq.internal",
        "http://10.0.0.5",
        "http://0.0.0.0",
        "http://[::]",
        "http://[::2]",
        "http://[::ffff:127.0.0.1]",
        "http://127.1",
        "http://2130706433",
        "http://127.0.0.1.nip.io",
        "http://localhost.",
        "http://localhost.evil.internal",
        "http://notlocalhost",
    ],
    ids=_id,
)
def test_a_base_uri_that_may_not_receive_a_credential(raw: str | None) -> None:
    assert parse_credentialed_base_uri(raw) is None


def test_unicode_whitespace_around_a_base_uri_is_removed() -> None:
    assert parse_credentialed_base_uri("\u3000https://iq.internal/\x85") == "https://iq.internal"


def test_the_transport_refuses_an_unsafe_base_uri_with_the_rule(token: str) -> None:
    kind, _status, text = outcome(lambda: transport(f"http://{token}.internal"))
    assert (kind, text) == ("ValueError", CREDENTIALED_BASE_URI_RULE)
    assert CREDENTIALED_BASE_URI_RULE == (
        "Use an https URL, or http only to 127.0.0.1, [::1] or localhost, without user info, query or fragment."
    )


@pytest.mark.parametrize("bad", ["\r\nX-Injected: 1", "\n", "\x00", "\x7f", "\x85", "€"])
def test_a_credential_a_header_cannot_carry_is_refused(bad: str, token: str) -> None:
    result = outcome(lambda: transport("https://iq.internal", {"X-Api-Key": token + bad}))
    assert result == ("ValueError", None, "A credential contains a character that an HTTP header cannot carry.")


# --- TLS -------------------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return write_certificate(tmp_path_factory.mktemp("tls"), ip_name(b"\x7f\x00\x00\x01"))


@pytest.fixture(scope="module")
def certificate_of_another_host(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return write_certificate(tmp_path_factory.mktemp("tls-other"), dns_name("other.internal"))


TLS_TEXT = (
    f"{WHAT} failed: no verified TLS connection. For a private certificate authority, set SSL_CERT_FILE to its "
    "certificate file."
)


def test_an_unverified_server_receives_nothing_when_the_host_disabled_the_default_checks(
    certificate: tuple[Path, Path], serve: Callable[..., Server], token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


def test_a_replaced_context_factory_that_does_not_verify_is_refused(
    certificate: tuple[Path, Path], serve: Callable[..., Server], token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ssl, "create_default_context", ssl._create_unverified_context)  # noqa: SLF001
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


def test_a_private_authority_is_trusted_through_ssl_cert_file(
    certificate: tuple[Path, Path], serve: Callable[..., Server], token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    server = serve(reply(b'{"ok": 1}'), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert result == ("ok", None, "{'ok': 1}")
    assert server.requests[0][2]["x-api-key"] == token


def test_a_trusted_certificate_of_another_host_is_refused(
    certificate_of_another_host: tuple[Path, Path],
    serve: Callable[..., Server],
    token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate_of_another_host[0]))
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate_of_another_host)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


# --- failures say a fixed text ---------------------------------------------------------------------------------------

MALFORMED = ("malformed", None, f"{WHAT} did not return the expected JSON.")
HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n"
BODY = b'{"items": [], "padding": "xxxxxxxxxxxx"}'


@pytest.mark.parametrize(
    ("body", "status", "expected"),
    [
        (b'{"a": "%s"}' % (b"x" * LIMIT), 200, ("too-large", None, f"{WHAT} returned more than {LIMIT} bytes.")),
        (gzip.compress(b'{"a": 1}')[:-6], 200, MALFORMED),
        (gzip.compress(b'{"a": 1}'), 200, MALFORMED),
        (b'{"a": "TOKEN"', 200, MALFORMED),
        (b'{"a": "TOKEN\xff"}', 200, MALFORMED),
        ('{"a": "TOKEN"}'.encode("utf-16"), 200, MALFORMED),
        (b"[" * 900, 200, MALFORMED),
        (b'["TOKEN"]', 200, MALFORMED),
        (b'"TOKEN"', 200, MALFORMED),
        (b"", 200, MALFORMED),
        (b'{"error": "TOKEN"}', 300, ("status", 300, f"{WHAT} returned HTTP 300.")),
        (b'{"error": "TOKEN"}', 401, ("status", 401, f"{WHAT} returned HTTP 401.")),
        (b'{"error": "TOKEN"}', 404, ("status", 404, f"{WHAT} returned HTTP 404.")),
        (b'{"error": "TOKEN"}', 500, ("status", 500, f"{WHAT} returned HTTP 500.")),
    ],
    ids=[
        "too-large",
        "truncated-gzip",
        "gzip",
        "invalid-json",
        "invalid-utf-8",
        "utf-16",
        "deep",
        "list",
        "text",
        "empty",
        "300",
        "401",
        "404",
        "500",
    ],
)
def test_a_bad_answer_gives_a_fixed_text(
    body: bytes, status: int, expected: tuple[str, int | None, str], serve: Callable[..., Server], token: str
) -> None:
    answer = reply(body.replace(b"TOKEN", token.encode()), status, reason=token, X_Echo=token)
    assert get(transport(serve(answer).base_uri, {"X-Api-Key": token})) == expected


def test_an_answer_of_exactly_the_limit_is_read(serve: Callable[..., Server]) -> None:
    body = b'{"a": "%s"}' % (b"x" * (LIMIT - 9))
    assert len(body) == LIMIT
    assert get(transport(serve(reply(body)).base_uri)) == ("ok", None, repr(json.loads(body)))


def test_an_answer_nested_too_deeply_gives_a_fixed_text(serve: Callable[..., Server]) -> None:
    client = transport(serve(reply(b"[" * 200_000)).base_uri)
    assert get(client, max_bytes=300_000) == MALFORMED


def test_an_object_is_refused_when_a_list_is_expected(serve: Callable[..., Server]) -> None:
    client = transport(serve(reply(b"{}")).base_uri)
    assert outcome(lambda: client.get_json("/x", None, LIMIT, WHAT, expect=list)) == MALFORMED


@pytest.mark.parametrize(
    "answer",
    [drip(HEAD + b"\r\n", BODY), drip(b"", HEAD + b"\r\n" + BODY)],
    ids=["body", "headers"],
)
def test_the_deadline_ends_an_answer_that_is_still_coming(answer: Answer, serve: Callable[..., Server]) -> None:
    deadline = ScanDeadline(0.4)
    client = ProviderTransport(serve(answer).base_uri, {}, deadline)
    assert get(client) == ("deadline", None, f"{WHAT} was cut short: the scan deadline was reached.")
    assert deadline.check_expired() is True


@pytest.mark.parametrize(
    "answer",
    [drip(HEAD + b"\r\n", BODY), drip(b"", HEAD + b"\r\n" + BODY)],
    ids=["body", "headers"],
)
def test_the_request_timeout_covers_the_whole_answer(answer: Answer, serve: Callable[..., Server]) -> None:
    deadline = ScanDeadline(30.0)
    client = ProviderTransport(serve(answer).base_uri, {}, deadline, timeout=0.4)
    assert get(client) == ("timeout", None, f"{WHAT} failed: no complete answer in time.")
    assert deadline.check_expired() is False


def test_no_request_is_sent_after_the_deadline(serve: Callable[..., Server]) -> None:
    server = serve(reply(b"{}"))
    now = [0.0]
    client = ProviderTransport(server.base_uri, {}, ScanDeadline(1.0, lambda: now[0]))  # type: ignore[arg-type]
    now[0] = 1.0
    result = get(client)
    assert server.requests == []
    assert result[0] == "deadline"


def test_a_connection_closed_without_an_answer_gives_a_fixed_text(serve: Callable[..., Server]) -> None:
    server = serve(lambda handler: handler.wfile.write(b""))
    assert get(transport(server.base_uri)) == ("transport", None, f"{WHAT} failed: the connection broke.")


# --- the credential stays inside the transport -----------------------------------------------------------------------


def test_the_transport_does_not_show_its_credential(token: str) -> None:
    client = transport("https://iq.internal", {"X-Api-Key": token})
    shown = {"repr": repr(client), "str": str(client), "vars": str(vars(client)), "format": f"{client}"}
    assert {name for name, text in shown.items() if token in text} == set()


def test_a_pickled_transport_holds_no_credential(token: str) -> None:
    try:
        pickled = pickle.dumps(transport("https://iq.internal", {"X-Api-Key": token}))
    except (AttributeError, TypeError, pickle.PicklingError) as error:
        pickled = str(error).encode()
    assert token.encode() not in pickled


@pytest.mark.parametrize("status", [200, 302, 401])
def test_an_error_carries_no_other_exception(status: int, serve: Callable[..., Server], token: str) -> None:
    server = serve(reply(token.encode(), status, reason=token, Location=f"https://{token}.internal"))
    client = transport(server.base_uri, {"X-Api-Key": token})
    caught: list[BaseException] = []
    try:
        client.get_json("/x", None, LIMIT, WHAT)
    except Exception as error:
        caught.append(error)
    assert [type(error) for error in caught] == [ProviderHttpError]
    assert caught[0].__cause__ is None
    assert caught[0].__context__ is None
    assert token not in repr(caught[0])
    assert token.encode() not in pickle.dumps(caught[0])


def test_building_a_transport_opens_nothing(no_side_effects: SideEffectGuard, token: str) -> None:
    built = [
        parse_credentialed_base_uri("https://iq.internal"),
        type(transport("https://iq.internal", {"X-Api-Key": token})).__name__,
    ]
    assert built == ["https://iq.internal", "ProviderTransport"]
    assert no_side_effects.violations == []


def test_the_default_context_is_the_transports_own(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[..., Server]
) -> None:
    built: list[ssl.SSLContext] = []
    create = ssl.create_default_context

    def spy() -> ssl.SSLContext:
        built.append(create())
        return built[-1]

    monkeypatch.setattr(ssl, "create_default_context", spy)
    plain = transport(serve(reply(b"{}")).base_uri)
    get(plain)
    assert built == []
    secure = transport(f"https://127.0.0.1:{closed_port()}")
    get(secure)
    get(secure)
    assert len(built) == 1
    assert built[0].verify_mode is ssl.CERT_REQUIRED
    assert built[0].check_hostname is True
