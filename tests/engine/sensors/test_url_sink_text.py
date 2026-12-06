"""Outbound-URL sink parsing, normalization, redaction, masking, and B1-B5/B8 unit tests."""

from __future__ import annotations

import io
from typing import Any

import pytest

from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.sinks.sql import cut_target
from sharpit.engine.sensors.sinks.url import (
    MAX_FIRST_LINE,
    SEPARATOR,
    Url,
    mask_url_target,
    normalize_path,
    redact_span,
)
from sharpit.engine.sensors.sinks.values import MAX_SPANS


def _spans(text: str, *pairs: tuple[str, int]) -> list[tuple[int, int, int]]:
    collected: list[tuple[int, int, int]] = []
    for value, value_index in pairs:
        pos = 0
        while len(collected) < MAX_SPANS:
            at = text.find(value, pos)
            if at < 0:
                break
            collected.append((value_index, at, at + len(value)))
            pos = at + len(value)
    return collected


# ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
def test_urls_are_their_origin_the_redacted_path_and_the_query_keys_only() -> None:
    raw = "https://user:p%2Fss@api.example.com:8443/files/alice/42/x%3Fy?token=abc%26z%3Dsecret&q=alice#frag"
    url = Url.of(raw)
    assert url is not None
    assert "p/ss" not in url.text
    assert "user" not in url.text
    assert "frag" not in url.text
    spans = _spans(url.text, ("alice", 0))
    assert url.target(spans, ("user",)) == "https://api.example.com:8443/files/{user}/{id}/x?y?token&q"


# ported: SinkTextTests.aValueInTheHostKeepsNoUrlTarget
def test_a_value_in_the_host_keeps_no_url_target() -> None:
    url = Url.of("http://alice.example.com/x")
    assert url is not None
    assert url.target(_spans(url.text, ("alice", 0)), ("tenant",)) is None


# ported: SinkTextTests.redactionReplacesEverySpanByItsNameAndFailsClosedAcrossABound
def test_redaction_replaces_every_span_by_its_name_and_fails_closed_across_a_bound() -> None:
    text = "http://h/a/alice/b/alice"
    spans = _spans(text, ("alice", 0))
    assert redact_span(text, 0, len(text), spans, ("user",)) == "http://h/a/{user}/b/{user}"
    assert redact_span(text, 0, 13, spans, ("user",)) is None


def test_normalize_path_replaces_digits_and_uuids_and_defaults_empty_to_slash() -> None:
    assert normalize_path("") == "/"
    assert normalize_path("/") == "/"
    assert normalize_path("/orders/42/items/550e8400-e29b-41d4-a716-446655440000/raw") == (
        "/orders/{id}/items/{id}/raw"
    )
    assert normalize_path("/orders/v2/items") == "/orders/v2/items"


def test_matched_numeric_path_segment_keeps_parameter_name_while_unmatched_digits_become_id() -> None:
    url = Url.of("https://api.example.com/orders/4242/items/99")
    assert url is not None
    spans = _spans(url.text, ("4242", 0))
    assert url.target(spans, ("order_id",)) == "https://api.example.com/orders/{order_id}/items/{id}"


def test_origin_lowercases_scheme_and_host_drops_default_ports_and_brackets_ipv6() -> None:
    u_http = Url.of("HTTP://API.Example.COM:80/items?q=alice")
    u_https = Url.of("HTTPS://[::1]:443/items?q=alice")
    u_custom = Url.of("HTTPS://[::1]:8443?q=alice")
    assert u_http is not None
    assert u_https is not None
    assert u_custom is not None
    assert u_http.origin == "http://api.example.com"
    assert u_https.origin == "https://[::1]"
    assert u_custom.origin == "https://[::1]:8443"
    assert u_custom.target(_spans(u_custom.text, ("alice", 0)), ("q",)) == "https://[::1]:8443/?q"


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL])
def test_matrix_parameters_are_masked_at_every_exposure(exposure: Exposure) -> None:
    masker = Masker(exposure, False)
    url = Url.of("https://api.example.com/a/b;jsessionid=XYZ;mode=fast/items?q=alice")
    assert url is not None
    target = url.target(_spans(url.text, ("alice", 0)), ("q",), masker)
    assert target == "https://api.example.com/a/b;jsessionid=******;mode=******/items?q"
    assert "XYZ" not in str(target)
    assert "fast" not in str(target)
    assert mask_url_target("https://api.example.com/x;k=1&m=2?q", masker) == (
        "https://api.example.com/x;k=******&m=******?q"
    )


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL])
def test_secret_path_segments_query_keys_parameter_names_and_console_token_are_masked(exposure: Exposure) -> None:
    aws_key = "".join(("AKIA", "IOSFODNN7EXAMPLE"))
    stripe_key = "_".join(("sk", "live", "abcdef1234567890abcd"))
    jwt = ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "sig1234567890abcdef"))
    console_token = "console-secret-token-999"
    masker = Masker(exposure, False, token=console_token)

    url = Url.of(f"https://api.example.com/keys/{aws_key}/{console_token}/alice?{stripe_key}=1&{jwt}=2&q=alice")
    assert url is not None
    target = url.target(_spans(url.text, ("alice", 0)), (aws_key,), masker)
    assert target == "https://api.example.com/keys/******/******/{******}?******&******&q"
    for secret in (aws_key, stripe_key, jwt, console_token):
        assert secret not in str(target)


def test_decoded_nul_is_replaced_so_it_cannot_fake_a_component_boundary() -> None:
    url = Url.of("https://api.example.com/a%00b?k%001=v%001&q=alice")
    assert url is not None
    assert SEPARATOR not in url.text[url.path_start : url.path_end]
    assert url.target(_spans(url.text, ("alice", 0)), ("q",)) == "https://api.example.com/a\ufffdb?k\ufffd1&q"


def test_span_crossing_component_boundary_keeps_no_target() -> None:
    url = Url.of("https://api.example.com/items?key=val")
    assert url is not None
    cross_origin = [(0, len(url.origin) - 2, url.path_start + 3)]
    cross_query = [(0, url.path_end - 2, url.key_spans[0][0] + 2)]
    cross_pair = [(0, url.key_spans[0][0], url.key_spans[0][1] + 2)]
    assert url.target(cross_origin, ("p",)) is None
    assert url.target(cross_query, ("p",)) is None
    assert url.target(cross_pair, ("p",)) is None


class _HostConn:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port


def test_b1_from_request_line_never_iterates_or_reads_non_bytes_bodies() -> None:
    conn = _HostConn("api.example.com", 443)
    consumed = False

    def gen() -> Any:
        nonlocal consumed
        consumed = True
        yield b"GET /a HTTP/1.1\r\n\r\n"

    class ExplodingReader:
        def read(self, *_args: Any) -> bytes:
            raise AssertionError("read() must not be called")

        def __iter__(self) -> Any:
            raise AssertionError("__iter__() must not be called")

        def __len__(self) -> int:
            raise AssertionError("__len__() must not be called")

    g = gen()
    assert Url.from_request_line(conn, g) is None
    assert consumed is False
    assert Url.from_request_line(conn, ExplodingReader()) is None
    assert Url.from_request_line(conn, memoryview(b"GET /a HTTP/1.1\r\n\r\n")) is None
    assert Url.from_request_line(conn, io.BytesIO(b"GET /a HTTP/1.1\r\n\r\n")) is None


def test_b2_first_line_scan_is_bounded_and_accepts_only_valid_http1_request_line() -> None:
    conn = _HostConn("api.example.com", 80)
    assert Url.from_request_line(conn, b"x" * 100_000) is None
    assert Url.from_request_line(conn, b'{"a": "b"}\r\n{"c": 1}') is None
    assert Url.from_request_line(conn, b"GET /" + b"a" * MAX_FIRST_LINE + b" HTTP/1.1\r\n") is None
    assert Url.from_request_line(conn, b"GET /a b HTTP/1.1\r\n") is None
    assert Url.from_request_line(conn, b"GET /a HTTP/2.0\r\n") is None

    parsed = Url.from_request_line(
        conn, bytearray(b"POST /items?q=alice HTTP/1.1\r\nAuthorization: Basic secret\r\n\r\n")
    )
    assert parsed is not None
    assert parsed.origin == "http://api.example.com"
    assert "Authorization" not in parsed.text
    assert "secret" not in parsed.text


def test_b3_reads_vars_conn_only_never_properties_and_detects_https_tunnel_and_ipv6() -> None:
    class GuardedConn:
        def __init__(self, **fields: Any) -> None:
            self.__dict__.update(fields)

        @property
        def host(self) -> str:
            raise AssertionError("host property must not be accessed")

        @property
        def port(self) -> int:
            raise AssertionError("port property must not be accessed")

        @property
        def _dns_host(self) -> str:
            raise AssertionError("_dns_host property must not be accessed")

        @property
        def _tunnel_host(self) -> str:
            raise AssertionError("_tunnel_host property must not be accessed")

        @property
        def _tunnel_port(self) -> int:
            raise AssertionError("_tunnel_port property must not be accessed")

    class CustomHTTPSConnection(GuardedConn):
        pass

    payload = b"GET /v1/items?q=alice HTTP/1.1\r\nHost: x\r\n\r\n"

    urllib3_conn = CustomHTTPSConnection(_dns_host="API.Example.COM", port=443)
    u1 = Url.from_request_line(urllib3_conn, payload)
    assert u1 is not None
    assert u1.origin == "https://api.example.com"

    tunnel_conn = CustomHTTPSConnection(host="proxy.local", port=8080, _tunnel_host="Target.Example", _tunnel_port=8443)
    u2 = Url.from_request_line(tunnel_conn, payload)
    assert u2 is not None
    assert u2.origin == "https://target.example:8443"

    ipv6_conn = GuardedConn(host="::1", port=8080)
    u3 = Url.from_request_line(ipv6_conn, payload)
    assert u3 is not None
    assert u3.origin == "http://[::1]:8080"


def test_b4_proxy_forms_and_origin_double_slash_path() -> None:
    conn = _HostConn("good.example", 80)

    abs_url = Url.from_request_line(
        conn, b"GET http://user:pass@Target.Example:80/a/b?q=alice#frag HTTP/1.1\r\nHost: Target.Example\r\n\r\n"
    )
    assert abs_url is not None
    assert abs_url.origin == "http://target.example"
    assert "user" not in abs_url.text
    assert "pass" not in abs_url.text
    assert "frag" not in abs_url.text
    assert abs_url.target(_spans(abs_url.text, ("alice", 0)), ("q",)) == "http://target.example/a/b?q"

    assert (
        Url.from_request_line(conn, b"CONNECT target.example:443 HTTP/1.1\r\nHost: target.example:443\r\n\r\n") is None
    )
    assert Url.from_request_line(conn, b"OPTIONS * HTTP/1.1\r\nHost: good.example\r\n\r\n") is None

    double_slash = Url.from_request_line(
        conn, b"GET //evil.example/path?q=alice HTTP/1.1\r\nHost: good.example\r\n\r\n"
    )
    assert double_slash is not None
    assert double_slash.origin == "http://good.example"
    assert (
        double_slash.target(_spans(double_slash.text, ("alice", 0)), ("q",))
        == "http://good.example/evil.example/path?q"
    )


def test_b8_and_invalid_urls() -> None:
    assert Url.of("mailto:alice@example.com") is None
    assert Url.of("file:///etc/passwd") is None
    assert Url.of("http://[::1/bad") is None
    assert Url.of("http://example.com:99999/a") is None

    long_seg = "x" * 1100
    url = Url.of(f"https://api.example.com/{long_seg}/alice")
    assert url is not None
    rendered = cut_target(url.target(_spans(url.text, ("alice", 0)), ("name",)))
    assert rendered is not None
    assert len(rendered) == 1001
    assert rendered.endswith("…")
