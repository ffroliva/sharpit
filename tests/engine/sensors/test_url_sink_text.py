"""Outbound-URL sink parsing, normalization, redaction, masking, and B1-B5/B8 unit tests."""

from __future__ import annotations

import io
from typing import Any

import pytest
from tests.host_secrets import CASE_BOUND, HOST_SECRETS, PLACES

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.sinks.matcher import SecuritySinksSensor, SinkMatcher
from sharpit.engine.sensors.sinks.sql import cut_target
from sharpit.engine.sensors.sinks.url import (
    MAX_FIRST_LINE,
    SEPARATOR,
    Url,
    mask_url_target,
    normalize_path,
    redact_span,
    send_match_text,
    unmatched_send,
    url_match_text,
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


# ported: RestClientTraceGroupingTests.normalizesUuidPathSegmentsForGrouping
def test_normalize_path_replaces_digits_and_uuids_and_defaults_empty_to_slash() -> None:
    assert normalize_path("") == "/"
    assert normalize_path("/") == "/"
    assert normalize_path("/orders/42/items/550e8400-e29b-41d4-a716-446655440000/raw") == (
        "/orders/{id}/items/{id}/raw"
    )
    assert normalize_path("/orders/\u0661\u0662\u0663/items") == "/orders/{id}/items"
    assert normalize_path("/orders/v2/items") == "/orders/v2/items"
    assert normalize_path("/orders/\u00b2/items") == "/orders/\u00b2/items"


# ported: SinkTextTests.redactionReplacesEverySpanByItsNameAndFailsClosedAcrossABound
def test_adjacent_matched_values_render_as_one_placeholder() -> None:
    text = "http://h\x00/a/alicebob/x"
    start = text.index("alice")
    spans = [(0, start, start + 5), (1, start + 5, start + 8)]
    assert redact_span(text, 9, len(text), spans, ("user", "other")) == "/a/{user}/x"

    url = Url.of("https://api.example.com/a/alicebob/x")
    assert url is not None
    u_start = url.text.index("alice")
    u_spans = [(0, u_start, u_start + 5), (1, u_start + 5, u_start + 8)]
    assert url.target(u_spans, ("user", "other")) == "https://api.example.com/a/{user}/x"


def test_matched_numeric_path_segment_keeps_parameter_name_while_unmatched_digits_become_id() -> None:
    url = Url.of("https://api.example.com/orders/4242/items/99")
    assert url is not None
    spans = _spans(url.text, ("4242", 0))
    assert url.target(spans, ("order_id",)) == "https://api.example.com/orders/{order_id}/items/{id}"


# ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
def test_origin_kept_as_given_and_brackets_ipv6() -> None:
    u_http = Url.of("HTTP://API.Example.COM:80/items?q=alice")
    u_https = Url.of("HTTPS://[::1]:443/items?q=alice")
    u_custom = Url.of("HTTPS://[::1]:8443?q=alice")
    assert u_http is not None
    assert u_https is not None
    assert u_custom is not None
    assert u_http.origin == "HTTP://API.Example.COM:80"
    assert u_https.origin == "HTTPS://[::1]:443"
    assert u_custom.origin == "HTTPS://[::1]:8443"
    assert u_custom.text == "HTTPS://[::1]:8443\x00\x00q=alice"
    assert u_custom.target(_spans(u_custom.text, ("alice", 0)), ("q",)) == "HTTPS://[::1]:8443/?q"


# ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
def test_empty_path_and_trailing_empty_query_key_match_bootui() -> None:
    url = Url.of("https://example.com?q=alice&")
    assert url is not None
    assert url.text == "https://example.com\x00\x00q=alice"
    assert url.target(_spans(url.text, ("alice", 0)), ("q",)) == "https://example.com/?q"

    empty_q = Url.of("https://example.com/a?&")
    assert empty_q is not None
    assert empty_q.key_spans == ()
    assert empty_q.target((), ()) == "https://example.com/a"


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


# ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
def test_decoded_nul_uses_replacement_while_invalid_query_escape_falls_back_to_raw() -> None:
    url = Url.of("https://api.example.com/a%00b?k%001=v%001&bad%ZZ=jos%C3%A9%ZZ&q=alice")
    assert url is not None
    assert SEPARATOR not in url.text[url.path_start : url.path_end]
    assert url.target(_spans(url.text, ("alice", 0)), ("q",)) == "https://api.example.com/a\ufffdb?k\ufffd1&bad%ZZ&q"
    assert "josé" not in url.text


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL])
def test_mask_url_target_preserves_matrix_masking_with_decoded_qmark(exposure: Exposure) -> None:
    masker = Masker(exposure, False)
    u = Url.of("https://api.example.com/a;token=%3Fsecret/b/alice?q=alice")
    assert u is not None
    rendered = u.target(_spans(u.text, ("alice", 0)), ("q",), masker)
    assert rendered == "https://api.example.com/a;token=******/b/{q}?q"
    assert "secret" not in str(rendered)
    assert "secret" not in mask_url_target(str(rendered), masker)

    for variant in (
        "https://api.example.com/a/x;token=?secret",
        "https://api.example.com/a/x?y;sid=secret",
        "https://api.example.com/a/x?y;sid=secret?q",
    ):
        masked = mask_url_target(variant, masker)
        assert "secret" not in masked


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
        yield b"GET /a/alice HTTP/1.1\r\n\r\n"

    class ExplodingReader:
        def read(self, *_args: Any) -> bytes:
            raise AssertionError("read() must not be called")

        def __iter__(self) -> Any:
            raise AssertionError("__iter__() must not be called")

        def __len__(self) -> int:
            raise AssertionError("__len__() must not be called")

    req = RequestInfo("r-b1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        g = gen()
        assert sensor.record("http.client.send", (conn, g)) == ()
        assert consumed is False
        assert sensor.record("http.client.send", (conn, ExplodingReader())) == ()
        assert sensor.record("http.client.send", (conn, memoryview(b"GET /a/alice HTTP/1.1\r\n\r\n"))) == ()
        assert sensor.record("http.client.send", (conn, io.BytesIO(b"GET /a/alice HTTP/1.1\r\n\r\n"))) == ()
    finally:
        REQUEST.reset(token)


def test_b2_first_line_scan_is_bounded_and_accepts_only_valid_http1_request_line() -> None:
    conn = _HostConn("api.example.com", 80)
    req = RequestInfo("r-b2", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        assert sensor.record("http.client.send", (conn, b"alice" * 20_000)) == ()
        assert sensor.record("http.client.send", (conn, b'{"alice": "b"}\r\n{"c": 1}')) == ()
        assert (
            sensor.record("http.client.send", (conn, b"GET /alice/" + b"a" * MAX_FIRST_LINE + b" HTTP/1.1\r\n")) == ()
        )
        assert sensor.record("http.client.send", (conn, b"GET /alice b HTTP/1.1\r\n")) == ()
        assert sensor.record("http.client.send", (conn, b"GET /alice HTTP/2.0\r\n")) == ()

        rows = sensor.record(
            "http.client.send",
            (conn, bytearray(b"POST /items?q=alice HTTP/1.1\r\nAuthorization: Basic secret\r\n\r\n")),
        )
        assert len(rows) == 1
        assert rows[0]["target"] == "http://api.example.com/items?q"
        assert "Authorization" not in str(rows)
        assert "secret" not in str(rows)
    finally:
        REQUEST.reset(token)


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
    req = RequestInfo("r-b3", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))

        urllib3_conn = CustomHTTPSConnection(_dns_host="API.Example.COM", port=443)
        r1 = sensor.record("http.client.send", (urllib3_conn, payload))
        assert len(r1) == 1
        assert r1[0]["target"] == "https://API.Example.COM/v1/items?q"

        tunnel_conn = CustomHTTPSConnection(
            host="proxy.local", port=8080, _tunnel_host="Target.Example", _tunnel_port=8443
        )
        r2 = sensor.record("http.client.send", (tunnel_conn, payload))
        assert len(r2) == 1
        assert r2[0]["target"] == "https://Target.Example:8443/v1/items?q"

        ipv6_conn = GuardedConn(host="::1", port=8080)
        r3 = sensor.record("http.client.send", (ipv6_conn, payload))
        assert len(r3) == 1
        assert r3[0]["target"] == "http://[::1]:8080/v1/items?q"
    finally:
        REQUEST.reset(token)


def test_b4_proxy_forms_and_origin_double_slash_path() -> None:
    conn = _HostConn("good.example", 80)
    req = RequestInfo("r-b4", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))

        r_abs = sensor.record(
            "http.client.send",
            (conn, b"GET http://user:pass@Target.Example:80/a/b?q=alice#frag HTTP/1.1\r\nHost: Target.Example\r\n\r\n"),
        )
        assert len(r_abs) == 1
        assert r_abs[0]["target"] == "http://Target.Example:80/a/b?q"
        assert "user" not in str(r_abs)
        assert "pass" not in str(r_abs)
        assert "frag" not in str(r_abs)

        assert (
            sensor.record(
                "http.client.send",
                (conn, b"CONNECT target.example:443/alice HTTP/1.1\r\nHost: target.example:443\r\n\r\n"),
            )
            == ()
        )
        assert sensor.record("http.client.send", (conn, b"OPTIONS * HTTP/1.1\r\nHost: good.example\r\n\r\n")) == ()

        r_double = sensor.record(
            "http.client.send",
            (conn, b"GET //evil.example/path?q=alice HTTP/1.1\r\nHost: good.example\r\n\r\n"),
        )
        assert len(r_double) == 1
        assert r_double[0]["target"] == "http://good.example/evil.example/path?q"
    finally:
        REQUEST.reset(token)


# ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
def test_b8_and_invalid_urls() -> None:
    assert Url.of("mailto:alice@example.com") is None
    assert Url.of("http://[::1/bad") is None
    assert Url.of("http://example.com:99999/a") is None

    ftp_url = Url.of("ftp://Files.Example.COM:21/a/alice")
    file_url = Url.of("file:///etc/alice")
    assert ftp_url is not None
    assert ftp_url.origin == "ftp://Files.Example.COM:21"
    assert file_url is not None
    assert file_url.origin == "file://"

    long_seg = "x" * 1100
    url = Url.of(f"https://api.example.com/{long_seg}/alice")
    assert url is not None
    rendered = cut_target(url.target(_spans(url.text, ("alice", 0)), ("name",)))
    assert rendered is not None
    assert len(rendered) == 1001
    assert rendered.endswith("…")


def test_url_match_text_and_url_of_parity_over_awkward_urls() -> None:
    conn = _HostConn("api.example.com", 443)
    urls = [
        "http://h.example?zzalice-x/y",
        "http://h.example?q=alice-x/y",
        "http://h.example#frag/alice-x",
        "http://h.example?k=1&alice-x/y",
        "http://h.example",
        "http://user:p%2Fss@h.example:8080/a;sid=1?q=alice#frag",
        "http://u%401:p%3A2@127.0.0.1:8080/a?q=alice",
        "http://[::1]:8080/a?q=alice",
        "https://[fe80::1]/a?q=alice",
        "HTTP://API.Example.COM:80/a;m=1?k1&k2=alice&",
        "http://h.example/a%00b?k%001=v%001",
        "http://h.example/a?",
        "http://h.example/a??",
        "http://h.example/a?#frag",
        "http://h.example/" + "a" * (MAX_FIRST_LINE - 18) + "?q=alice",  # the cut leaves an empty query
    ]
    for raw in urls:
        parsed = Url.of(raw)
        assert url_match_text(raw) == (parsed.text if parsed is not None else None)

    lines = [
        b"GET http://h.example?zzalice-x/y HTTP/1.1\r\nHost: h.example\r\n\r\n",
        b"GET http://user:pw@Target.Example:80/a;m=1?q=alice#frag HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET //evil.example/path?q=alice HTTP/1.1\r\nHost: api.example.com\r\n\r\n",
        b"GET /items? HTTP/1.1\r\nHost: api.example.com\r\n\r\n",
        b"GET http://h.example/items? HTTP/1.1\r\nHost: h.example\r\n\r\n",
        b"GET /items#frag HTTP/1.1\r\nHost: api.example.com\r\n\r\n",
        b"CONNECT target.example:443 HTTP/1.1\r\n\r\n",
        b"OPTIONS * HTTP/1.1\r\n\r\n",
    ]
    for line in lines:
        parsed = Url.from_request_line(conn, line)
        assert send_match_text(conn, line) == (parsed.text if parsed is not None else None)


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("urllib.Request", ("http://h.example/alice-x?", None, None, "GET")),
        ("http.client.send", (_HostConn("proxy.local", 8080), b"GET http://h.example/alice-x? HTTP/1.1\r\n\r\n")),
    ],
)
def test_a_url_with_an_empty_query_keeps_its_target(event: str, args: tuple[Any, ...]) -> None:
    req = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        assert [row["target"] for row in sensor.record(event, args)] == ["http://h.example/{q}"]
    finally:
        REQUEST.reset(token)


def test_sensor_redacts_query_before_slash_and_absolute_form_proxy() -> None:
    req = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        matcher = SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn")
        sensor = SecuritySinksSensor(matcher)
        rows_u = sensor.record("urllib.Request", ("http://h.example?zzalice-x/y", None, {}, "GET"))
        assert len(rows_u) == 1
        assert rows_u[0]["target"] == "http://h.example/?zz{q}/y"

        sensor.wipe()
        rows_s = sensor.record(
            "http.client.send",
            (_HostConn("proxy.local", 8080), b"GET http://h.example?zzalice-x/y HTTP/1.1\r\n\r\n"),
        )
        assert len(rows_s) == 1
        assert rows_s[0]["target"] == "http://h.example/?zz{q}/y"
    finally:
        REQUEST.reset(token)


def test_b3_conn_origin_runs_no_host_code_on_getattribute_slots_or_dict_property() -> None:
    calls: list[str] = []

    class GetAttrConn:
        def __init__(self) -> None:
            object.__setattr__(self, "unused", 1)

        def __getattribute__(self, name: str) -> Any:
            calls.append(f"getattribute:{name}")
            return object.__getattribute__(self, name)

    class SlottedGetattrConn:
        __slots__ = ("_h",)

        def __init__(self) -> None:
            self._h = "api.example.com"

        def __getattr__(self, name: str) -> Any:
            calls.append(f"getattr:{name}")
            raise RuntimeError(f"unexpected __getattr__({name})")

    class PropDictConn:
        @property
        def __dict__(self) -> dict[str, Any]:
            calls.append("property:__dict__")
            raise RuntimeError("unexpected __dict__ property")

    req = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        for conn in (GetAttrConn(), SlottedGetattrConn(), PropDictConn()):
            calls.clear()
            raised: BaseException | None = None
            rows: tuple[Any, ...] = ()
            try:
                rows = sensor.record("http.client.send", (conn, b"GET /a/alice-x HTTP/1.1\r\n\r\n"))
            except BaseException as exc:  # noqa: BLE001
                raised = exc
            assert raised is None
            assert calls == []
            assert rows == ()
    finally:
        REQUEST.reset(token)


def test_long_urllib_url_is_bounded_before_parse_and_drops_target(monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine.sensors.sinks import url as url_module

    seen_lengths: list[int] = []
    real_urlsplit = url_module.urlsplit

    def spy_urlsplit(raw: str) -> Any:
        seen_lengths.append(len(raw))
        return real_urlsplit(raw)

    monkeypatch.setattr(url_module, "urlsplit", spy_urlsplit)
    big_url = f"https://api.example.com/items/alice-x/{'z' * 1_000_000}"
    req = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        rows = sensor.record("urllib.Request", (big_url, None, {}, "GET"))
    finally:
        REQUEST.reset(token)

    assert all(length <= MAX_FIRST_LINE for length in seen_lengths)
    assert len(rows) == 1
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0


def _record_url(
    event: str,
    target_path_or_url: str,
    query: bytes,
    *,
    conn: Any = None,
    masker: Masker | None = None,
) -> tuple[Any, ...]:
    req = RequestInfo("r-reg", "ctx", "GET", "/", None, 0, None, scope={"query_string": query, "path_params": {}})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn", masker=masker))
        if event == "urllib.Request":
            return sensor.record(event, (target_path_or_url, None, {}, "GET"))
        host_conn = conn if conn is not None else _HostConn("h.example", 80)
        line = f"GET {target_path_or_url} HTTP/1.1\r\nHost: h.example\r\n\r\n".encode()
        return sensor.record(event, (host_conn, line))
    finally:
        REQUEST.reset(token)


@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_nul_in_path_or_query_still_decodes_other_percent_encoded_values(event: str) -> None:
    query = b"a=bobby-x&b=jos%C3%A9-luis"
    cases = (
        ("/x/jos%C3%A9-luis/bobby-x%00", "http://h.example/x/{b}/{a}\ufffd"),
        ("/x?jos%C3%A9-luis-bobby-x%00=1", "http://h.example/x?{b}-{a}\ufffd"),
        ("/x?k=jos%C3%A9-luis-bobby-x%00", "http://h.example/x?k"),
    )
    for path, expected_target in cases:
        raw_arg = f"http://h.example{path}" if event == "urllib.Request" else path
        rows = _record_url(event, raw_arg, query)
        assert {r["parameter"] for r in rows} == {"a", "b"}
        assert all(r["target"] == expected_target for r in rows)


@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_encoded_userinfo_in_authority_keeps_no_target_for_both_events(event: str) -> None:
    raw_url = "http://u%3Ap%40host.test/a/alice?q=alice"
    rows = _record_url(event, raw_url, b"q=alice", conn=_HostConn("proxy.local", 8080))
    assert len(rows) == 1
    assert rows[0]["parameter"] == "q"
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0


def test_encoded_host_on_conn_origin_keeps_no_target() -> None:
    rows = _record_url("http.client.send", "/a/alice?q=alice", b"q=alice", conn=_HostConn("u%3Ap%40host.test", 80))
    assert len(rows) == 1
    assert rows[0]["parameter"] == "q"
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0


def test_b3_conn_origin_runs_no_host_metaclass_code_and_blocks_keyboard_interrupt() -> None:
    calls: list[str] = []
    armed = False

    class BoomMeta(type):
        def __getattribute__(cls, name: str) -> Any:
            if armed:
                calls.append(f"__getattribute__:{name}")
                raise KeyboardInterrupt("host metaclass __getattribute__")
            return super().__getattribute__(name)

        def __hash__(cls) -> int:
            if armed:
                calls.append("__hash__")
                raise KeyboardInterrupt("host metaclass __hash__")
            return super().__hash__()

        def __eq__(cls, other: object) -> bool:
            if armed:
                calls.append("__eq__")
                raise KeyboardInterrupt("host metaclass __eq__")
            return super().__eq__(other)

    class BoomHTTPSConn(metaclass=BoomMeta):
        def __init__(self) -> None:
            self.host = "h.example"
            self.port = 443

    conn = BoomHTTPSConn()
    armed = True
    req = RequestInfo("r-meta", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        raised: BaseException | None = None
        rows: tuple[Any, ...] = ()
        try:
            rows = sensor.record("http.client.send", (conn, b"GET /p/alice-x HTTP/1.1\r\n\r\n"))
        except BaseException as exc:  # noqa: BLE001
            raised = exc
        assert raised is None
        assert calls == []
        assert len(rows) == 1
        assert rows[0]["target"] == "https://h.example/p/{q}"
    finally:
        armed = False
        REQUEST.reset(token)


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL])
@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_matrix_value_with_encoded_slash_and_semicolon_masks_entire_value(exposure: Exposure, event: str) -> None:
    masker = Masker(exposure, False)
    cases = (
        ("/a;token=abc%2Fdef-ghi/b/alice-x?q=alice-x", "http://h.example/a;token=******/b/{q}?q"),
        ("/a;token=abc%2F42/b/alice-x?q=alice-x", "http://h.example/a;token=******/b/{q}?q"),
        ("/a;token=abc%3Bdef-ghi/b/alice-x?q=alice-x", "http://h.example/a;token=******/b/{q}?q"),
        ("/a;token=alice-x%2Fdef-ghi/b?q=alice-x", "http://h.example/a;token=******/b?q"),
    )
    for path, expected_target in cases:
        raw_arg = f"http://h.example{path}" if event == "urllib.Request" else path
        rows = _record_url(event, raw_arg, b"q=alice-x", masker=masker)
        assert len(rows) == 1
        assert rows[0]["target"] == expected_target
        assert "def-ghi" not in str(rows[0]["target"])
        assert "abc" not in str(rows[0]["target"])


@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_invalid_query_escape_keeps_no_target_and_hides_raw_values_and_secrets(event: str) -> None:
    query = b"a=bobby-x&b=jos%C3%A9-luis"
    secret = "_".join(("sk", "live", "4eC39HqLyjWDarjtT1zdp7dc"))
    secret_escaped = secret.replace("_", "%5F")
    cases = (
        ("/x/bobby-x?jos%C3%A9-luis%=1", ("jos",)),
        (f"/x/bobby-x?{secret_escaped}%=1", ("sk",)),
        ("/x/bobby-x?k=jos%C3%A9-luis%", ("jos",)),
    )
    for path, forbidden_parts in cases:
        raw_arg = f"http://h.example{path}" if event == "urllib.Request" else path
        rows = _record_url(event, raw_arg, query)
        assert len(rows) == 1
        assert rows[0]["parameter"] == "a"
        assert rows[0]["target"] is None
        assert rows[0]["redactedHash"] == 0
        for part in forbidden_parts:
            assert part not in str(rows)


@pytest.mark.parametrize("attr", ["__mro__", "__name__", "__dict__"])
def test_conn_origin_bypasses_metaclass_property_descriptors(attr: str) -> None:
    calls: list[str] = []
    armed = False
    real_descr = type.__dict__[attr]

    def getter(cls: type[object]) -> object:
        if armed:
            calls.append(f"property:{attr}")
            raise KeyboardInterrupt(attr)
        return real_descr.__get__(cls, type(cls))

    meta = type(f"PropMeta_{attr.strip('_')}", (type,), {attr: property(getter)})

    class PropConn(metaclass=meta):
        def __init__(self) -> None:
            self.host = "h.example"
            self.port = 80

    conn = PropConn()
    armed = True
    req = RequestInfo("r-meta-prop", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        raised: BaseException | None = None
        rows: tuple[Any, ...] = ()
        try:
            rows = sensor.record("http.client.send", (conn, b"GET /p/alice-x HTTP/1.1\r\n\r\n"))
        except BaseException as exc:  # noqa: BLE001
            raised = exc
        assert raised is None
        assert calls == []
        assert len(rows) == 1
        assert rows[0]["target"] == "http://h.example/p/{q}"
    finally:
        armed = False
        REQUEST.reset(token)


def test_conn_origin_rejects_str_subclass_name_without_running_contains() -> None:
    calls: list[str] = []

    class EvilStr(str):
        __slots__ = ()

        def __contains__(self, item: object) -> bool:
            calls.append("name.__contains__")
            raise KeyboardInterrupt("name.__contains__")

    class NamedConn:
        def __init__(self) -> None:
            self.host = "h.example"
            self.port = 80

    NamedConn.__name__ = EvilStr("NamedConn")
    conn = NamedConn()
    req = RequestInfo("r-evil-name", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        raised: BaseException | None = None
        rows: tuple[Any, ...] = ()
        try:
            rows = sensor.record("http.client.send", (conn, b"GET /p/alice-x HTTP/1.1\r\n\r\n"))
        except BaseException as exc:  # noqa: BLE001
            raised = exc
        assert raised is None
        assert calls == []
        assert rows == ()
    finally:
        REQUEST.reset(token)


@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_invalid_path_escape_keeps_no_target_and_hides_raw_values_and_secrets(event: str) -> None:
    query = b"a=bobby-x&b=jos%C3%A9-luis"
    secret_escaped = "%5F".join(("sk", "live", "%Z4eC39HqLyjWDarjtT1zdp7dc"))
    cases = (
        (f"/x/{secret_escaped}/bobby-x", ("sk", "4eC39")),
        ("/x/jos%C3%A9-luis%/bobby-x", ("jos",)),
    )
    for path, forbidden_parts in cases:
        raw_arg = f"http://h.example{path}" if event == "urllib.Request" else path
        rows = _record_url(event, raw_arg, query)
        assert "a" in {row["parameter"] for row in rows}
        assert {row["target"] for row in rows} == {None}
        assert {row["redactedHash"] for row in rows} == {0}
        for part in forbidden_parts:
            assert part not in str(rows)


def test_conn_origin_never_compares_a_class_namespace_key_colliding_with_dict() -> None:
    calls: list[str] = []
    armed = False

    class Colliding:
        def __hash__(self) -> int:
            return hash("__dict__")

        def __eq__(self, other: object) -> bool:
            if not armed:
                return NotImplemented
            calls.append("key.__eq__")
            raise KeyboardInterrupt("key.__eq__")

    def init(self: object) -> None:
        vars(self).update(host="h.example", port=80)

    collide_conn = type("CollideConn", (), {Colliding(): 1, "__init__": init})
    conn = collide_conn()
    armed = True
    req = RequestInfo("r-collide", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice-x"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        raised: BaseException | None = None
        rows: tuple[Any, ...] = ()
        try:
            rows = sensor.record("http.client.send", (conn, b"GET /p/alice-x HTTP/1.1\r\n\r\n"))
        except BaseException as exc:  # noqa: BLE001
            raised = exc
        assert raised is None
        assert calls == []
        assert rows == ()
    finally:
        armed = False
        REQUEST.reset(token)


def test_8kib_bound_behavior_for_urllib_and_http_client_send() -> None:
    query = b"a=bobby-x"
    under_path = f"/bobby-x/{'y' * 8000}"
    over_path = f"/bobby-x/{'y' * 8200}"
    past_path = f"/{'y' * 8200}/bobby-x"

    u_under = _record_url("urllib.Request", f"http://h.example{under_path}", query)
    s_under = _record_url("http.client.send", under_path, query)
    assert len(u_under) == 1
    assert str(u_under[0]["target"]).startswith("http://h.example/{a}/")
    assert len(s_under) == 1
    assert str(s_under[0]["target"]).startswith("http://h.example/{a}/")

    u_over = _record_url("urllib.Request", f"http://h.example{over_path}", query)
    s_over = _record_url("http.client.send", over_path, query)
    assert len(u_over) == 1
    assert u_over[0]["parameter"] == "a"
    assert u_over[0]["target"] is None
    assert u_over[0]["redactedHash"] == 0
    assert s_over == ()

    assert _record_url("urllib.Request", f"http://h.example{past_path}", query) == ()
    assert _record_url("http.client.send", past_path, query) == ()


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("shape", HOST_SECRETS)
def test_a_host_that_holds_a_secret_is_hidden_as_given(shape: str, place: str) -> None:
    host = PLACES[place].format(HOST_SECRETS[shape])
    url = Url.from_parts(f"https://{host}:8443", "/v1/alice", "k=v")
    target = url.target(_spans(url.text, ("alice", 0)), ("q",), Masker(Exposure.FULL, False))
    shown = str(target).replace(host, "(shown)")  # apart from the assertion, which prints the arguments of its calls
    assert shown == "https://******/v1/{q}?k"


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("shape", HOST_SECRETS)
def test_a_host_that_holds_a_secret_is_hidden_in_lower_case_unless_only_its_case_tells(shape: str, place: str) -> None:
    host = PLACES[place].format(HOST_SECRETS[shape]).lower()
    url = Url.from_parts(f"https://{host}", "/v1/alice", "k=v")
    target = url.target(_spans(url.text, ("alice", 0)), ("q",), Masker(Exposure.FULL, False))
    shown = str(target).replace(host, "(shown)")
    assert shown == ("https://(shown)/v1/{q}?k" if shape in CASE_BOUND else "https://******/v1/{q}?k")


@pytest.mark.parametrize(
    "authority",
    [
        "api.example.com",
        "AKIRA.example",
        "akira.example",
        "auth.example.com:8443",
        "token.example.com",
        "session.id.example:80",
        "asia-pacific-region-1.example.com",
        "d111111abcdef8.cloudfront.net",
        "0a1b2c3d4e5f60718293a4b5c6d7e8f9.cdn.example.net",
        "bucket.s3.eu-west-1.amazonaws.com",
        "xn--bcher-kva.example",
        "localhost:8000",
        "[2001:db8::dead:beef]:8443",
    ],
)
def test_an_ordinary_host_is_shown(authority: str) -> None:
    url = Url.from_parts(f"https://{authority}", "/alice", "")
    target = url.target(_spans(url.text, ("alice", 0)), ("q",), Masker(Exposure.MASKED, True))
    assert target == f"https://{authority}/{{q}}"


def test_the_console_s_own_token_in_a_host_is_hidden_in_lower_case() -> None:
    token = "OWN-" + "K7" * 8
    url = Url.from_parts(f"https://{token.lower()}.example", "/alice", "")
    target = url.target(_spans(url.text, ("alice", 0)), ("q",), Masker(Exposure.FULL, False, token))
    assert target == "https://******/{q}"


def test_an_ordinary_label_shaped_like_a_key_id_is_hidden() -> None:
    # the cost of reading a lower-case host in capitals: 20 letters and digits that start with "asia" or "akia"
    url = Url.from_parts("https://asiapacificregion001.example", "/alice", "")
    assert url.target(_spans(url.text, ("alice", 0)), ("q",)) == "https://******/{q}"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"GET other HTTP/1.1\r\n", "unread"),
        (b"GET /owners HTTP/1.1\r\n", "unread"),  # asked only when the origin of the connection was not read
        (b"GET /" + b"a" * 8192 + b" HTTP/1.1\r\n", "urlsCut"),
        (b"GET /" + b"a" * 9000 + b"\n", "urlsCut"),
        (b"GET /a\nb HTTP/1.1\r\n", "unread"),
        (b"hello\nworld " * 900, None),
        (b"\r\n" + b"y" * 9000, None),
        (b"POST /owners", None),
        (b"x" * 9000, None),
        (b"hello world " * 900, None),
        (b'{"name": "Davis"}\r\n', None),
        (memoryview(b"GET /owners HTTP/1.1\r\n"), None),
        ([b"GET /owners HTTP/1.1\r\n"], None),
    ],
)
def test_only_a_request_line_that_was_not_compared_is_a_gap(data: object, reason: str | None) -> None:
    assert unmatched_send(data) == reason
