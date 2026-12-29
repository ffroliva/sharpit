"""The transport for provider requests that carry a credential: where it may go, and what it may say when it fails.

The servers are real loopback sockets, because urllib's redirect, proxy and TLS behaviour is what is under test.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import pickle
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from tests.scaling import assert_linear

from conftest import SideEffectGuard
from sharpit.engine.capture.correlation import INTERNAL
from sharpit.engine.collectors.vulns import provider_transport
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider_transport import (
    CREDENTIALED_BASE_URI_RULE,
    ProviderHttpError,
    ProviderTransport,
    parse_credentialed_base_uri,
)
from vulns.loopback import CHUNKED, Answer, Serve, drip, flood, listening, peak, reply
from vulns.tlscert import dns_name, ip_name, write_certificate

WHAT = "Acme SCA query"
HIDDEN = "******"
LIMIT = 1000
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture
def token() -> str:
    return secrets.token_hex(24)


@pytest.fixture(autouse=True)
def no_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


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
def test_get_sends_the_credential_below_the_base_path(serve: Serve, token: str) -> None:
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
def test_send_posts_json(method: str, serve: Serve, token: str) -> None:
    server = serve(reply(b'{"token": "x"}'))
    client = transport(server.base_uri, {"Authorization": f"Bearer {token}"})
    answer = client.send_json(method, "/api/bom", {"name": "é"}, LIMIT, WHAT)
    assert answer == {"token": "x"}
    sent, path, headers, body = server.requests[0]
    assert (sent, path) == (method, "/api/bom")
    assert headers["authorization"] == f"Bearer {token}"
    assert headers["content-type"] == "application/json"
    assert json.loads(body) == {"name": "é"}


def test_a_list_is_returned_when_a_list_is_expected(serve: Serve) -> None:
    client = transport(serve(reply(b"[1, 2]")).base_uri)
    assert outcome(lambda: client.get_json("/x", None, LIMIT, WHAT, expect=list)) == ("ok", None, "[1, 2]")


@pytest.mark.parametrize("scheme", ["", "Bearer ", "token "])
@pytest.mark.parametrize("split", ["", "/) "])
def test_an_answer_never_holds_a_credential_that_was_sent(scheme: str, split: str, serve: Serve, token: str) -> None:
    secret = token[:20] + split + token[20:]
    body = {f"k {secret}": [secret, {"url": f"https://e.org/?k={quote(secret, safe='')}", "n": 1}], "keep": "é"}
    client = transport(serve(reply(json.dumps(body).encode())).base_uri, {"Authorization": scheme + secret})
    kept = f"https://e.org/?k={HIDDEN}"
    assert client.get_json("/x", None, LIMIT, WHAT) == {f"k {HIDDEN}": [HIDDEN, {"url": kept, "n": 1}], "keep": "é"}


def test_an_answer_never_holds_a_secret_that_the_header_has_in_another_form(serve: Serve, token: str) -> None:
    user, pair = "us/er", base64.b64encode(f"us/er:{token}".encode()).decode()
    body = json.dumps([f"{user} {token} {pair}", quote(user, safe=""), pair.rstrip("="), "kept"]).encode()
    client: Any = ProviderTransport(
        serve(reply(body)).base_uri,
        {"Authorization": f"Basic {pair}"},
        ScanDeadline(30.0),
        **{"secrets": (user, token, pair.rstrip("="))},
    )
    answer = client.get_json("/x", None, LIMIT, WHAT, expect=list)
    assert [text.replace("=", "") for text in answer] == [f"{HIDDEN} {HIDDEN} {HIDDEN}", HIDDEN, HIDDEN, "kept"]
    assert client._clean(f"a {user} b") == f"a {HIDDEN} b"


def test_a_sent_body_can_have_a_query(serve: Serve) -> None:
    server = serve(reply(b"{}"))
    client: Any = transport(server.base_uri)
    client.send_json("POST", "/x", {}, LIMIT, WHAT, query={"stage": "a b&c"})
    assert server.requests[0][1] == "/x?stage=a%20b%26c"


def test_an_answer_never_holds_a_lone_surrogate(serve: Serve) -> None:
    server = serve(reply(rb'{"a\ud800": ["\udfff", "\ud83d\ude00"]}'))
    answer = transport(server.base_uri).get_json("/x", None, LIMIT, WHAT)
    assert ascii(answer) == ascii({"a\ufffd": ["\ufffd", "\U0001f600"]})


# BootUI DependencyTrackVulnerabilityProvider.reachedTotalCount reads this header; its reader decides what a count means
@pytest.mark.parametrize(
    ("header", "total"),
    [
        ("2", 2),
        (" 620 ", 620),
        ("0", 0),
        (None, None),
        ("", None),
        ("-1", None),
        ("2.0", None),
        ("many", None),
        ("\u00b2", None),
        ("9" * 19, None),
    ],
)
def test_a_page_comes_with_the_total_count_of_its_header(header: str | None, total: int | None, serve: Serve) -> None:
    headers = {} if header is None else {"X_Total_Count": header}
    client: Any = transport(serve(reply(b"[1, 2]", **headers)).base_uri)
    assert outcome(lambda: client.get_page("/x", {"page": 1}, LIMIT, WHAT)) == ("ok", None, repr(([1, 2], total)))


def test_a_page_keeps_the_limits_of_a_request(serve: Serve, token: str) -> None:
    second = serve(reply(b"[]"))
    answers = [reply(b"[]", 302, Location=second.base_uri), reply(b"[" + b"1," * LIMIT + b"1]"), reply(b"{}")]
    client: Any = transport(serve(lambda handler: answers.pop(0)(handler)).base_uri, {"X-Api-Key": token})
    kinds = [outcome(lambda: client.get_page("/x", None, LIMIT, WHAT))[0] for _ in range(3)]
    assert kinds == ["redirect", "too-large", "malformed"]
    assert second.requests == []


def test_requests_are_marked_as_sharpits_own(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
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
    status: int, method: str, serve: Serve, token: str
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
    name: str, no_proxy: str, scheme: str, serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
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


def refuse_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a closed port does, without the two seconds that Windows takes for it."""

    def refuse(*_args: Any, **_kwargs: Any) -> socket.socket:
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"])
def test_a_failed_connection_names_a_set_proxy_variable(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_connections(monkeypatch)
    client = transport("https://127.0.0.1:1")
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
        "/a/..;/b",
        "/a/..;v=1/b",
        "/a/..%5c..%5cb",
        "/a/%252e%252e/b",
        "/a/%252E./b",
        "/a/%2e%2e%2fb",
        "/a/%2e%2e%3b/b",
        "/a/%25252525252525252525252e/b",
        "/a/%252525252525252525252541/b",
        "/a?b=1",
        "/a#b",
        "/a b",
        "/a\\b",
        "/a%zz",
        "/a\r\nX-Injected: 1",
        "/é",
    ],
)
def test_a_path_that_could_leave_the_base_uri_is_refused(path: str, serve: Serve) -> None:
    server = serve(reply(b"{}"))
    result = get(transport(server.base_uri + "/platform"), path)
    assert server.requests == []
    assert result == (
        "address",
        None,
        f"{WHAT} was not sent: its address is not below the configured base URI.",
    )


@pytest.mark.parametrize(
    "path",
    ["/a/x%2Fy", "/a/100%25", "/a/x%252Fy", "/a/%40scope%2Fname", "/a/x%5Cy", "/a/..b", "/a/b..;c", "/a/...", "/a//b"],
)
def test_an_encoded_token_that_is_no_dot_segment_is_sent_as_it_is(path: str, serve: Serve) -> None:
    server = serve(reply(b"{}"))
    result = get(transport(server.base_uri), path)
    assert result == ("ok", None, "{}")
    assert [sent for _method, sent, _headers, _body in server.requests] == [path]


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


@pytest.mark.parametrize("unit", ["a", "%41", "a%41", "%4a%"])
@pytest.mark.parametrize(
    "refused",
    [
        lambda text: get(transport("https://iq.internal"), f"/{text}")[0] == "address",
        lambda text: parse_credentialed_base_uri(f"https://iq.internal/{text}") is None,
    ],
    ids=["path", "base-uri"],
)
def test_refusing_a_long_address_takes_time_in_proportion_to_its_length(
    refused: Callable[[str], bool], unit: str
) -> None:
    def entry_at(length: int) -> Callable[[str], object]:
        text = unit * (length // len(unit)) + " x"

        def run(_text: str) -> None:
            assert refused(text)

        return run

    assert_linear(entry_at, lambda _size: "", (8_000, 16_000, 32_000))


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


def connect_as(monkeypatch: pytest.MonkeyPatch, port: int, peer: tuple[Any, ...]) -> None:
    """Every name leads to ``port`` here, on a connection whose other end calls itself ``peer``."""

    class Elsewhere(socket.socket):
        def getpeername(self) -> Any:
            return peer

    connect = socket.create_connection
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda _address, *args, **kwargs: Elsewhere(
            fileno=connect(("127.0.0.1", port), *args, **kwargs).detach(),
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
        ),
    )


def test_localhost_that_leads_to_the_loopback_interface_receives_the_credential(
    serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(reply(b"{}"))
    connect_as(monkeypatch, server.port, ("::1", server.port, 0, 0))
    assert get(transport(f"http://localhost:{server.port}", {"X-Api-Key": token})) == ("ok", None, "{}")
    assert server.requests[0][2]["x-api-key"] == token


@pytest.mark.parametrize(
    "peer",
    [("203.0.113.9", 80), ("2001:db8::1", 80, 0, 0), ("::ffff:203.0.113.9", 80, 0, 0)],
    ids=["v4", "v6", "mapped"],
)
def test_localhost_that_leads_elsewhere_receives_nothing(
    peer: tuple[Any, ...], serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(reply(b"{}"))
    connect_as(monkeypatch, server.port, peer)
    result = get(transport(f"http://localhost:{server.port}", {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("cleartext", None, f"{WHAT} was not sent. {CREDENTIALED_BASE_URI_RULE}")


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
    certificate: tuple[Path, Path], serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


def test_a_replaced_context_factory_that_does_not_verify_is_refused(
    certificate: tuple[Path, Path], serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ssl, "create_default_context", ssl._create_unverified_context)  # noqa: SLF001
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


def test_a_private_authority_is_trusted_through_ssl_cert_file(
    certificate: tuple[Path, Path], serve: Serve, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    server = serve(reply(b'{"ok": 1}'), certificate)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert result == ("ok", None, "{'ok': 1}")
    assert server.requests[0][2]["x-api-key"] == token


def test_a_trusted_certificate_of_another_host_is_refused(
    certificate_of_another_host: tuple[Path, Path],
    serve: Serve,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate_of_another_host[0]))
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)  # noqa: SLF001
    server = serve(reply(b"{}"), certificate_of_another_host)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


def test_a_tls_server_may_have_any_address(
    certificate: tuple[Path, Path], serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    server = serve(reply(b"{}"), certificate)
    connect_as(monkeypatch, server.port, ("203.0.113.9", 443))
    assert get(transport(server.base_uri)) == ("ok", None, "{}")


@pytest.mark.parametrize(
    ("variable", "target"),
    [
        ("SSLKEYLOGFILE", "missing/file"),
        ("SSLKEYLOGFILE", "."),
        ("SSL_CERT_FILE", "missing/file"),
        ("SSL_CERT_FILE", "."),
        ("SSL_CERT_FILE", "garbage"),
    ],
)
def test_a_wrong_tls_file_gives_the_tls_text(
    variable: str,
    target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    serve: Serve,
) -> None:
    (tmp_path / "garbage").write_bytes(b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    monkeypatch.setenv(variable, str(tmp_path / target))
    server = serve(reply(b"{}"), certificate)
    result = get(transport(server.base_uri))
    assert server.requests == []
    assert result == ("tls", None, TLS_TEXT)


# --- failures say a fixed text ---------------------------------------------------------------------------------------

MALFORMED = ("malformed", None, f"{WHAT} did not return the expected JSON.")
BROKEN = ("transport", None, f"{WHAT} failed: the connection broke.")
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
    body: bytes, status: int, expected: tuple[str, int | None, str], serve: Serve, token: str
) -> None:
    answer = reply(body.replace(b"TOKEN", token.encode()), status, reason=token, X_Echo=token)
    assert get(transport(serve(answer).base_uri, {"X-Api-Key": token})) == expected


def test_an_answer_of_exactly_the_limit_is_read(serve: Serve) -> None:
    body = b'{"a": "%s"}' % (b"x" * (LIMIT - 9))
    assert len(body) == LIMIT
    assert get(transport(serve(reply(body)).base_uri)) == ("ok", None, repr(json.loads(body)))


def test_an_answer_nested_too_deeply_gives_a_fixed_text(serve: Serve) -> None:
    client = transport(serve(reply(b"[" * 200_000)).base_uri)
    assert get(client, max_bytes=300_000) == MALFORMED


def test_an_object_is_refused_when_a_list_is_expected(serve: Serve) -> None:
    client = transport(serve(reply(b"{}")).base_uri)
    assert outcome(lambda: client.get_json("/x", None, LIMIT, WHAT, expect=list)) == MALFORMED


@pytest.mark.parametrize(
    "answer",
    [drip(HEAD + b"\r\n", BODY), drip(b"", HEAD + b"\r\n" + BODY)],
    ids=["body", "headers"],
)
def test_the_deadline_ends_an_answer_that_is_still_coming(answer: Answer, serve: Serve) -> None:
    deadline = ScanDeadline(0.4)
    client = ProviderTransport(serve(answer).base_uri, {}, deadline)
    assert get(client) == ("deadline", None, f"{WHAT} was cut short: the scan deadline was reached.")
    assert deadline.check_expired() is True


@pytest.mark.parametrize(
    "answer",
    [drip(HEAD + b"\r\n", BODY), drip(b"", HEAD + b"\r\n" + BODY)],
    ids=["body", "headers"],
)
def test_the_request_timeout_covers_the_whole_answer(answer: Answer, serve: Serve) -> None:
    deadline = ScanDeadline(30.0)
    client = ProviderTransport(serve(answer).base_uri, {}, deadline, timeout=0.4)
    assert get(client) == ("timeout", None, f"{WHAT} failed: no complete answer in time.")
    assert deadline.check_expired() is False


def test_no_request_is_sent_after_the_deadline(serve: Serve) -> None:
    server = serve(reply(b"{}"))
    now = [0.0]
    client = ProviderTransport(server.base_uri, {}, ScanDeadline(1.0, lambda: now[0]))  # type: ignore[arg-type]
    now[0] = 1.0
    result = get(client)
    assert server.requests == []
    assert result[0] == "deadline"


def test_a_connection_closed_without_an_answer_gives_a_fixed_text(serve: Serve) -> None:
    server = serve(lambda handler: handler.wfile.write(b""))
    assert get(transport(server.base_uri)) == ("transport", None, f"{WHAT} failed: the connection broke.")


def test_a_broken_status_line_gives_a_fixed_text(serve: Serve, token: str) -> None:
    server = serve(lambda handler: handler.wfile.write(token.encode() + b"\r\n\r\n"))
    assert get(transport(server.base_uri)) == ("transport", None, f"{WHAT} failed: the connection broke.")


def test_a_timeout_cut_to_the_deadline_is_the_deadlines(serve: Serve) -> None:
    server = serve(lambda _handler: time.sleep(0.6))
    deadline = ScanDeadline(0.3, lambda: 0.0)  # type: ignore[arg-type]  # a coarse clock that has not moved yet
    result = get(ProviderTransport(server.base_uri, {}, deadline))
    assert result == ("deadline", None, f"{WHAT} was cut short: the scan deadline was reached.")
    assert deadline.check_expired() is True


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (CHUNKED + b"-1\r\n", BROKEN),
        (CHUNKED + b"7FFFFFFF\r\n", ("too-large", None, f"{WHAT} returned more than {LIMIT} bytes.")),
        (b"HTTP/1.1 200 OK\r\n\r\n", ("too-large", None, f"{WHAT} returned more than {LIMIT} bytes.")),
    ],
    ids=["negative-chunk", "large-chunk", "no-length"],
)
def test_no_more_than_the_limit_and_one_read_is_held(
    head: bytes, expected: tuple[str, int | None, str], serve: Serve
) -> None:
    client = transport(serve(flood(head)).base_uri)
    results: list[tuple[str, int | None, str]] = []
    held = peak(lambda: results.append(get(client)))
    assert held < 512 * 1024  # one read is at most io.DEFAULT_BUFFER_SIZE, 128 KiB on Python 3.14
    assert results == [expected]


def test_a_negative_chunk_size_is_refused_when_the_connection_ends_there(serve: Serve) -> None:
    server = serve(lambda handler: handler.wfile.write(CHUNKED + b"-1\r\n"))
    assert get(transport(server.base_uri)) == BROKEN


def test_a_chunked_answer_is_read_whole(serve: Serve) -> None:
    server = serve(lambda handler: handler.wfile.write(CHUNKED + b'5\r\n{"a":\r\n3\r\n 1}\r\n0\r\n\r\n'))
    assert get(transport(server.base_uri)) == ("ok", None, "{'a': 1}")


# --- one limit for the whole request ---------------------------------------------------------------------------------

BUDGET = 0.6
STEP_BUDGET = 4.0  # generous for the earlier step; an injected clock leaves only STEP_LEFT for the step under test
STEP_LEFT = 0.3
NOT_SENT = ("connect", None, f"{WHAT} failed: the server could not be reached.")


class _Clock:
    """Real monotonic time plus test-controlled jumps, injected only into ``provider_transport``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._real = time.monotonic
        self._offset = 0.0
        self.started: float | None = None
        monkeypatch.setattr(provider_transport, "time", SimpleNamespace(monotonic=self))

    def __call__(self) -> float:
        now = self._real() + self._offset
        if self.started is None:
            self.started = now
        return now

    def leave(self, budget: float, remaining: float) -> None:
        """Advance the clock so ``time_limit(budget)`` has ``remaining`` seconds left from now."""
        assert self.started is not None
        target = self.started + budget - remaining
        now = self._real() + self._offset
        if target > now:
            self._offset += target - now


def connect_slowly(monkeypatch: pytest.MonkeyPatch, after: Callable[[], None] | None = None) -> list[float]:
    """Record the timeouts passed to ``socket.create_connection`` and run ``after`` once connected."""
    given: list[float] = []
    connect = socket.create_connection

    def spy(address: Any, timeout: float, *args: Any, **kwargs: Any) -> socket.socket:
        given.append(timeout)
        sock = connect(address, timeout, *args, **kwargs)
        if after is not None:
            after()
        return sock

    monkeypatch.setattr(socket, "create_connection", spy)
    return given


def test_connecting_waits_no_longer_than_the_budget(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    given = connect_slowly(monkeypatch)
    client = ProviderTransport(serve(reply(b"{}")).base_uri, {}, ScanDeadline(30.0), timeout=BUDGET)
    assert get(client)[0] == "ok"
    assert [0 < timeout <= BUDGET for timeout in given] == [True]


def test_the_tls_handshake_has_what_connecting_left(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock(monkeypatch)
    handshake_started: list[float] = []

    def after_connect() -> None:
        clock.leave(STEP_BUDGET, STEP_LEFT)
        handshake_started.append(time.monotonic())

    connect_slowly(monkeypatch, after=after_connect)
    with listening(lambda _connection: None) as port:
        client = ProviderTransport(f"https://127.0.0.1:{port}", {}, ScanDeadline(30.0), timeout=STEP_BUDGET)
        result = get(client)
        elapsed = time.monotonic() - handshake_started[0]
    assert elapsed < STEP_BUDGET * 0.5
    assert result == NOT_SENT


BIG = "x" * (16 * 1024 * 1024)  # more than the socket buffers of both ends hold: sending has to wait


def test_sending_has_what_the_handshake_left(certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock(monkeypatch)
    send_started: list[float] = []
    wrap = ssl.SSLContext.wrap_socket

    def wrap_and_advance(self: ssl.SSLContext, sock: socket.socket, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        tls = wrap(self, sock, *args, **kwargs)
        if not kwargs.get("server_side", False):
            clock.leave(STEP_BUDGET, STEP_LEFT)
            send_started.append(time.monotonic())
        return tls

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_and_advance)
    done = threading.Event()
    received = bytearray()

    def hold_after_headers(connection: socket.socket) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        with context.wrap_socket(connection, server_side=True) as tls:
            received.extend(tls.recv(16384))
            done.wait(30)

    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    with listening(hold_after_headers) as port:
        try:
            client = ProviderTransport(f"https://127.0.0.1:{port}", {}, ScanDeadline(30.0), timeout=STEP_BUDGET)
            result = outcome(lambda: client.send_json("PUT", "/x", BIG, LIMIT, WHAT))
            elapsed = time.monotonic() - send_started[0]
        finally:
            done.set()
    assert received  # the server already holds a part of the request
    assert elapsed < STEP_BUDGET * 0.5
    assert result == ("timeout", None, f"{WHAT} failed: no complete answer in time.")


def test_a_timeout_between_sending_headers_and_body_is_reported_as_timeout(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    original_send = provider_transport._TimedConnection.send  # noqa: SLF001
    calls = 0

    def expire_after_headers(self: Any, data: Any) -> None:
        nonlocal calls
        calls += 1
        original_send(self, data)
        if calls == 1:
            clock.leave(STEP_BUDGET, -0.1)

    monkeypatch.setattr(provider_transport._TimedConnection, "send", expire_after_headers)  # noqa: SLF001
    server = serve(reply(b"{}"))
    client = ProviderTransport(server.base_uri, {}, ScanDeadline(30.0), timeout=STEP_BUDGET)
    result = outcome(lambda: client.send_json("PUT", "/x", {"k": "v"}, LIMIT, WHAT))
    assert calls == 2
    assert result == ("timeout", None, f"{WHAT} failed: no complete answer in time.")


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


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_hosts_http_debug_mode_prints_nothing(
    scheme: str,
    certificate: tuple[Path, Path],
    serve: Serve,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)
    server = serve(reply(b"{}"), certificate if scheme == "https" else None)
    result = get(transport(server.base_uri, {"X-Api-Key": token}))
    printed = capfd.readouterr()
    shown = {name for name, text in (("out", printed.out), ("err", printed.err)) if text}  # never the text itself
    assert shown == set()
    assert result == ("ok", None, "{}")


@pytest.mark.parametrize("status", [200, 302, 401])
def test_an_error_carries_no_other_exception(status: int, serve: Serve, token: str) -> None:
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


def test_the_default_context_is_the_transports_own(monkeypatch: pytest.MonkeyPatch, serve: Serve) -> None:
    built: list[ssl.SSLContext] = []
    create = ssl.create_default_context

    def spy() -> ssl.SSLContext:
        built.append(create())
        return built[-1]

    monkeypatch.setattr(ssl, "create_default_context", spy)
    plain = transport(serve(reply(b"{}")).base_uri)
    get(plain)
    assert built == []
    refuse_connections(monkeypatch)
    secure = transport("https://127.0.0.1:1")
    get(secure)
    get(secure)
    assert len(built) == 1
    assert built[0].verify_mode is ssl.CERT_REQUIRED
    assert built[0].check_hostname is True
