"""Database URLs embedded in URL paths must hide their credentials on every path surface.

Covers raw and percent-encoded (``%2F``, ``%3A``, ``%40``) database URLs across ``mask_path``, ``mask_request_path``,
``mask_path_every_matrix``, ``mask_text``, traces, runtime journal, HTTP exchanges, log-tail streams, and route groups,
while leaving ordinary paths without ``://``, ``jdbc:`` or their encoded forms untouched.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from log_stream import read_log_stream
from sharpit import install
from sharpit.engine.capture import journal, sqlinsights, sqltrace, traces
from sharpit.engine.capture.exchanges import HttpExchangeBuffer, exchange_row
from sharpit.engine.masking import MASK, Exposure, Masker
from sharpit.engine.sqltext import Dialect

SECRET = "s3cr3tPass9x"
USER = "scott"
LOCAL = ("127.0.0.1", 50000)
MASKER = Masker(Exposure.MASKED, True)

URL_PATH_CASES: list[tuple[str, str]] = [
    ("oracle-thin-colon", f"/jdbc:oracle:thin:{USER}:{SECRET}@host"),
    ("oracle-thin-slash", f"/jdbc:oracle:thin:{USER}/{SECRET}@host:1521/db"),
    ("postgresql", f"/postgresql://{USER}:{SECRET}@host/db"),
    ("oracle-oracledb-colon", f"/oracle+oracledb://{USER}:{SECRET}@h/db"),
    ("oracle-oracledb-slash", f"/oracle+oracledb://{USER}/{SECRET}@h/db"),
    ("nested-prefix", f"/proxy/postgresql://{USER}:{SECRET}@host/db/items"),
    ("oracle-thin-colon-pct3a", f"/jdbc%3Aoracle%3Athin%3A{USER}%3A{SECRET}@host"),
    ("oracle-thin-slash-pct2f-pct3a", f"/jdbc%3Aoracle%3Athin%3A{USER}%2F{SECRET}@host:1521/db"),
    ("oracle-thin-slash-all-pct", f"/jdbc%3Aoracle%3Athin%3A{USER}%2F{SECRET}%40host%3A1521%2Fdb"),
    ("oracle-thin-raw-scheme-pct2f", f"/jdbc:oracle:thin:{USER}%2F{SECRET}@host:1521/db"),
    ("oracle-thin-raw-scheme-pct3a", f"/jdbc:oracle:thin:{USER}%3A{SECRET}@host"),
    ("postgresql-pct", f"/postgresql%3A%2F%2F{USER}%3A{SECRET}@host/db"),
    ("postgresql-pct-lower", f"/postgresql%3a%2f%2f{USER}%3a{SECRET}%40host%2fdb"),
    ("postgresql-mixed-pct2f", f"/postgresql:%2F%2F{USER}:{SECRET}@host/db"),
    ("postgresql-mixed-pct3a", f"/postgresql%3A//{USER}:{SECRET}@host/db"),
    ("postgresql-raw-pct40", f"/postgresql://{USER}:{SECRET}%40host/db"),
    ("oracle-oracledb-colon-pct", f"/oracle+oracledb%3A%2F%2F{USER}%3A{SECRET}@h/db"),
    ("oracle-oracledb-slash-pct", f"/oracle+oracledb%3A%2F%2F{USER}%2F{SECRET}@h/db"),
    ("oracle-oracledb-plus-pct", f"/oracle%2Boracledb%3A%2F%2F{USER}%2F{SECRET}%40h%2Fdb"),
    ("oracle-oracledb-raw-pct2f", f"/oracle+oracledb://{USER}%2F{SECRET}@h/db"),
]

ORDINARY_PATHS: list[str] = [
    "/",
    "/owners/42/pets",
    "/users/alice@example.com/profile",
    "/deploy/git@github.com:22/org/repo",
    "/items/a:b/c@d",
    "/api/v1/users/scott/tiger@host",
    "/foo%3Abar%2Fbaz@host/db",
    "/search/100%25/done",
    "/orders;page=2/42",
    "/a/b:c/d%2Fe%40f",
    "/postgresql://host/db",
    "/postgresql%3A%2F%2Fhost%2Fdb",
    "/postgresql%3A%2F%2Fhost%2Fusers%2Falice%40example.com",
    "/oracle+oracledb://h:1521/s",
    "/oracle+oracledb%3A%2F%2Fh%3A1521%2Fs",
    "/jdbc:oracle:thin:@host:1521/db",
    "/jdbc:oracle:thin:/@tnsalias",
    "/jdbc%3Aoracle%3Athin%3A%40host%2Fdb",
    "/jdbc%3Aoracle%3Athin%3A%2F%40tnsalias",
]


@pytest.mark.parametrize(
    "mask_fn",
    [Masker.mask_path, Masker.mask_request_path, Masker.mask_path_every_matrix],
    ids=["mask_path", "mask_request_path", "mask_path_every_matrix"],
)
@pytest.mark.parametrize(("case_id", "path"), URL_PATH_CASES, ids=[c[0] for c in URL_PATH_CASES])
def test_path_maskers_hide_url_credentials(mask_fn: Callable[[Masker, str], str], case_id: str, path: str) -> None:
    shown = mask_fn(MASKER, path)
    assert SECRET not in shown, (case_id, shown)
    assert USER not in shown, (case_id, shown)
    assert MASK in shown, (case_id, shown)


@pytest.mark.parametrize(("case_id", "path"), URL_PATH_CASES, ids=[c[0] for c in URL_PATH_CASES])
def test_mask_text_hides_raw_and_encoded_url_paths(case_id: str, path: str) -> None:
    shown = MASKER.mask_text(f"GET {path} HTTP/1.1 404")
    assert shown is not None
    assert SECRET not in shown, (case_id, shown)
    assert USER not in shown, (case_id, shown)


@pytest.mark.parametrize(("case_id", "path"), URL_PATH_CASES, ids=[c[0] for c in URL_PATH_CASES])
def test_metadata_only_path_maskers_hide_url_credentials(case_id: str, path: str) -> None:
    for mask_secrets in (True, False):
        masker = Masker(Exposure.METADATA_ONLY, mask_secrets)
        for mask_fn in (Masker.mask_path, Masker.mask_request_path, Masker.mask_path_every_matrix):
            shown = mask_fn(masker, path)
            assert SECRET not in shown, (case_id, mask_secrets, shown)
            assert USER not in shown, (case_id, mask_secrets, shown)


@pytest.mark.parametrize("path", ORDINARY_PATHS)
def test_ordinary_paths_and_credential_free_urls_stay_unchanged(path: str) -> None:
    assert MASKER.mask_path(path) == path
    assert MASKER.mask_request_path(path) == path
    if ";" not in path:
        assert MASKER.mask_path_every_matrix(path) == path


def _fake_span(trace_id: int, span_id: int, name: str, attributes: dict[str, Any]) -> Any:
    return SimpleNamespace(
        context=SimpleNamespace(trace_id=trace_id, span_id=span_id),
        parent=None,
        name=name,
        kind=SimpleNamespace(name="SERVER"),
        resource=SimpleNamespace(attributes={"service.name": "demo"}),
        instrumentation_scope=SimpleNamespace(name="demo"),
        start_time=1_000,
        end_time=2_000,
        status=SimpleNamespace(status_code=SimpleNamespace(name="OK"), description=None),
        attributes=attributes,
        events=(),
    )


@pytest.mark.parametrize(
    ("case_id", "path"),
    [
        ("oracle-colon", f"/jdbc:oracle:thin:{USER}:{SECRET}@host"),
        ("oracle-slash", f"/jdbc:oracle:thin:{USER}/{SECRET}@host:1521/db"),
        ("postgres", f"/postgresql://{USER}:{SECRET}@host/db"),
        ("oracledb", f"/oracle+oracledb://{USER}:{SECRET}@h/db"),
        ("oracledb-slash", f"/oracle+oracledb://{USER}/{SECRET}@h/db"),
        ("postgres-pct", f"/postgresql%3A%2F%2F{USER}%3A{SECRET}@host/db"),
        ("oracle-pct", f"/jdbc%3Aoracle%3Athin%3A{USER}%2F{SECRET}%40host%3A1521%2Fdb"),
    ],
)
def test_traces_and_journal_hide_url_credentials_in_paths(case_id: str, path: str) -> None:
    buf = traces.SpanBuffer(MASKER, application=lambda: None)
    span = _fake_span(
        1,
        2,
        f"GET {path}",
        {
            "http.target": path,
            "url.path": path,
            "url.full": f"http://localhost:8000{path}",
        },
    )
    buf.add(span)
    listed = buf.list(10)
    detail = buf.detail(listed["traces"][0]["traceId"])
    assert SECRET not in str(listed), case_id
    assert USER not in str(listed), case_id
    assert SECRET not in str(detail), case_id
    assert USER not in str(detail), case_id

    rj = journal.RuntimeJournal(masker=MASKER)
    rj.offer({"source": "http", "method": "GET", "path": path, "status": 404, "durationNanos": 1000, "epochMillis": 1})
    records = rj.records("http")
    assert SECRET not in str(records), case_id
    assert USER not in str(records), case_id


def test_trace_url_full_with_bare_jdbc_url_hides_credentials() -> None:
    shown = traces._path(MASKER, "url.full", f"jdbc:oracle:thin:{USER}/{SECRET}@host:1521/db")
    assert SECRET not in shown
    assert USER not in shown


def _has_both_access_log_lines(events: list[dict[str, Any]]) -> bool:
    messages = [e.get("message") or "" for e in events if e.get("logger") == "host.access"]
    return any("@host/db HTTP/1.1 404" in m for m in messages) and any(
        "@host:1521/db HTTP/1.1 404" in m for m in messages
    )


def test_exchanges_route_groups_and_log_stream_hide_url_credentials(tmp_path: Path) -> None:
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        state_dir=str(tmp_path),
        stream_max_seconds=0.05,
    )
    paths = [
        f"/jdbc:oracle:thin:{USER}:{SECRET}@host",
        f"/jdbc:oracle:thin:{USER}/{SECRET}@host:1521/db",
        f"/postgresql://{USER}:{SECRET}@host/db",
        f"/oracle+oracledb://{USER}:{SECRET}@h/db",
        f"/oracle+oracledb://{USER}/myonlyletters/{SECRET}@h/db",
        f"/postgresql%253A%252F%252F{USER}%253A{SECRET}@host/db",
        f"/jdbc%253Aoracle%253Athin%253A{USER}%252F{SECRET}@host:1521/db",
    ]
    try:
        with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
            for p in paths:
                client.get(p)
            logging.getLogger("host.access").warning(
                "GET /postgresql%%3A%%2F%%2F%s%%3A%s@host/db HTTP/1.1 404", USER, SECRET
            )
            logging.getLogger("host.access").warning(
                "GET /jdbc%%3Aoracle%%3Athin%%3A%s%%2F%s@host:1521/db HTTP/1.1 404", USER, SECRET
            )
            exchanges_text = client.get("/sharpit/api/http-exchanges?limit=500").text
            routes_text = client.get("/sharpit/api/http-exchanges/routes").text
            activity_text = client.get("/sharpit/api/activity?limit=500").text
            stream_response, _ = read_log_stream(client, ready=_has_both_access_log_lines)
            stream_text = stream_response.text
    finally:
        handle.uninstall_capture()

    for surface, body in (
        ("exchanges", exchanges_text),
        ("route-groups", routes_text),
        ("activity", activity_text),
        ("log-stream", stream_text),
    ):
        assert SECRET not in body, surface
        assert USER not in body, surface
        assert "myonlyletters" not in body, surface


def test_sql_insights_route_groups_hide_url_credentials() -> None:
    exchanges = HttpExchangeBuffer(10)
    recorder = sqltrace.SqlTraceRecorder(MASKER)
    row = exchange_row(
        MASKER,
        request_id="req-1",
        started_epoch_ns=1_000_000_000,
        method="GET",
        path=f"/oracle+oracledb://{USER}/{SECRET}@h/db",
        query_string=b"",
        status=404,
        duration_ms=5,
        size=0,
        client=LOCAL,
        user=None,
        request_headers=(),
        response_headers=(),
    )
    exchanges.add(row)
    recorder.record(
        "SELECT 1",
        duration_ns=1_000_000,
        thread="t",
        connection_id="c1",
        dialect=Dialect.SQLITE,
        request_id="req-1",
    )
    report = sqlinsights.insights_report(recorder, exchanges, None)
    assert report["attribution"]["routes"]
    assert SECRET not in str(report)
    assert USER not in str(report)


def test_path_url_masking_stays_linear_on_pathological_input() -> None:
    payload = "/" + "://a" * 20_000 + "jdbc%3A" * 5_000
    started = time.process_time()
    MASKER.mask_path(payload)
    assert time.process_time() - started < 1


ENCODED_DELIMITER_PASSWORD_CASES: list[tuple[str, str]] = [
    ("https-pct2f-raw-colon", f"https%3A%2F%2F{USER}:pa%2F{SECRET}%40db.example/x"),
    ("https-pct2f-all-pct", f"/https%3A%2F%2F{USER}%3Apa%2F{SECRET}%40db.example%2Fx"),
    ("pg-pct2f", f"/postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%40h%2Fd"),
    ("pg-pct3f", f"/postgresql%3A%2F%2F{USER}%3Apa%3F{SECRET}%40h%2Fd"),
    ("pg-pct23", f"/postgresql%3A%2F%2F{USER}%3Apa%23{SECRET}%40h%2Fd"),
    ("pg-pct2f-lower", f"/postgresql%3a%2f%2f{USER}%3apa%2f{SECRET}%40h%2fd"),
    ("pg-pct3f-lower", f"/postgresql%3a%2f%2f{USER}%3apa%3f{SECRET}%40h%2fd"),
    ("pg-pct23-lower", f"/postgresql%3a%2f%2f{USER}%3apa%23{SECRET}%40h%2fd"),
    ("pg-mixed-scheme-pct2f", f"/postgresql:%2F%2F{USER}:pa%2F{SECRET}@h/d"),
    ("pg-mixed-scheme-pct3a", f"/postgresql%3A//{USER}%3Apa%2F{SECRET}%40h%2Fd"),
    ("pg-mixed-scheme-slash-pct2f", f"/postgresql:/%2F{USER}%3Apa%3F{SECRET}%40h%2Fd"),
    ("redis-empty-user-pct2f", f"/redis%3A%2F%2F%3Apa%2F{SECRET}%40h%2F0"),
    ("pg-multiple-pct40-after-pct2f", f"/postgresql%3A%2F%2F{USER}%3Apa%2Fp%40{SECRET}%40h%2Fd"),
    ("pg-pct40-before-and-after-pct2f", f"/postgresql%3A%2F%2F{USER}%3Ap1%40pa%2F{SECRET}%40h%2Fd"),
    ("pg-pct2f-pct3f-pct23", f"/postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%3Fx%23y%40h%2Fd"),
]

ENCODED_AUTHORITY_BOUNDARY_CASES: list[tuple[str, str, str]] = [
    ("literal-slash", f"/postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%40h/alice@example.com", "/alice@example.com"),
    ("literal-query", f"/postgresql%3A%2F%2F{USER}%3Apa%3F{SECRET}%40h?u=alice@example.com", "?u=alice@example.com"),
    ("literal-hash", f"/postgresql%3A%2F%2F{USER}%3Apa%23{SECRET}%40h#alice@example.com", "#alice@example.com"),
    (
        "literal-dquote",
        f'"postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%40h%2Fd","alice@example.com"',
        ',"alice@example.com"',
    ),
    (
        "literal-squote",
        f"'postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%40h%2Fd','alice@example.com'",
        ",'alice@example.com'",
    ),
    ("literal-space", f"postgresql%3A%2F%2F{USER}%3Apa%2F{SECRET}%40h%2Fd alice@example.com", " alice@example.com"),
]


@pytest.mark.parametrize(
    "mask_fn",
    [Masker.mask_path, Masker.mask_request_path, Masker.mask_path_every_matrix],
    ids=["mask_path", "mask_request_path", "mask_path_every_matrix"],
)
@pytest.mark.parametrize(
    ("case_id", "path"),
    ENCODED_DELIMITER_PASSWORD_CASES,
    ids=[c[0] for c in ENCODED_DELIMITER_PASSWORD_CASES],
)
def test_encoded_url_password_delimiters_hidden_in_path_maskers(
    mask_fn: Callable[[Masker, str], str], case_id: str, path: str
) -> None:
    shown = mask_fn(MASKER, path)
    assert SECRET not in shown, (case_id, shown)
    assert MASK in shown, (case_id, shown)


@pytest.mark.parametrize(
    ("case_id", "path"),
    ENCODED_DELIMITER_PASSWORD_CASES,
    ids=[c[0] for c in ENCODED_DELIMITER_PASSWORD_CASES],
)
def test_encoded_url_password_delimiters_hidden_in_mask_text(case_id: str, path: str) -> None:
    shown = MASKER.mask_text(path)
    assert shown is not None
    assert SECRET not in shown, (case_id, shown)
    assert MASK in shown, (case_id, shown)


@pytest.mark.parametrize(
    ("case_id", "text", "kept"),
    ENCODED_AUTHORITY_BOUNDARY_CASES,
    ids=[c[0] for c in ENCODED_AUTHORITY_BOUNDARY_CASES],
)
def test_encoded_url_authority_stops_at_literal_delimiters(case_id: str, text: str, kept: str) -> None:
    shown = MASKER.mask_text(text)
    assert shown is not None
    assert SECRET not in shown, (case_id, shown)
    assert MASK in shown, (case_id, shown)
    assert kept in shown, (case_id, shown)


@pytest.mark.parametrize(
    "path",
    [
        f"postgresql://u:pa/{SECRET}@h/d",
        f"/postgresql://u:pa/{SECRET}@h/d",
        "/postgresql%3A%2F%2Fhost%2Fusers%2Falice%40example.com",
        "/postgresql%3A%2F%2Fhost%2Fusers%2Falice%40example.com%3A8080",
    ],
)
def test_literal_slash_and_colonless_encoded_urls_stay_unchanged(path: str) -> None:
    assert MASKER.mask_path(path) == path
    assert MASKER.mask_request_path(path) == path
    assert MASKER.mask_path_every_matrix(path) == path
    assert MASKER.mask_text(path) == path


def test_colonless_encoded_user_only_url_still_masks_userinfo() -> None:
    path = f"/https%3A%2F%2F{SECRET}%40sentry.example%2F1"
    for mask_fn in (Masker.mask_path, Masker.mask_request_path, Masker.mask_path_every_matrix):
        shown = mask_fn(MASKER, path)
        assert SECRET not in shown
        assert MASK in shown
    text_shown = MASKER.mask_text(path)
    assert text_shown is not None
    assert SECRET not in text_shown
    assert MASK in text_shown


@pytest.mark.parametrize(
    ("case_id", "path"),
    ENCODED_DELIMITER_PASSWORD_CASES,
    ids=[c[0] for c in ENCODED_DELIMITER_PASSWORD_CASES],
)
def test_metadata_only_hides_encoded_url_password_delimiters(case_id: str, path: str) -> None:
    for mask_secrets in (True, False):
        masker = Masker(Exposure.METADATA_ONLY, mask_secrets)
        for mask_fn in (Masker.mask_path, Masker.mask_request_path, Masker.mask_path_every_matrix):
            shown = mask_fn(masker, path)
            assert SECRET not in shown, (case_id, mask_secrets, shown)
            assert MASK in shown, (case_id, mask_secrets, shown)


MATRIX_URLS = [
    f"/fetch/https://{USER}:{SECRET};token=abc@db.example/x",
    f"/fetch/https://{USER}:{SECRET};x@db.example/x",
    f"/fetch/https://{USER}:a;b=c;{SECRET}@db.example/x",
    f"/fetch/https%3A%2F%2F{USER}%3A{SECRET};token=abc%40db.example/x",
]


@pytest.mark.parametrize("mask", ["mask_request_path", "mask_path_every_matrix"])
@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY])
@pytest.mark.parametrize("path", MATRIX_URLS)
def test_a_semicolon_in_the_password_of_a_url_does_not_show_it(path: str, exposure: Exposure, mask: str) -> None:
    """Matrix masking must not take the ``@`` away that marks the credentials."""
    shown = getattr(Masker(exposure, True), mask)(path)
    assert SECRET not in shown
    assert USER not in shown
    assert "db.example/x" in shown


@pytest.mark.parametrize("path", [
    f"/a/https:/{USER}:{SECRET}@host/x", f"/a/https%3A%2F{USER}%3A{SECRET}%40host/x",
    f"/a/postgresql:/{USER}:p@{SECRET}@host/x", f"/a/https:/{SECRET}@host/x", f"/a/http%3A%2F{SECRET}%40host/x",
])  # fmt: skip
def test_a_url_whose_slashes_a_proxy_merged_hides_its_credentials(path: str) -> None:
    shown = MASKER.mask_request_path(path)
    assert SECRET not in shown
    assert "host/x" in shown


@pytest.mark.parametrize("path", ["/C:/Users/me@home", "/a:/b@c/d", "/t/12:30:/x@y", "/npm:/@scope/pkg", "/x:/y:8/z@w"])
def test_an_ordinary_path_with_a_colon_and_a_slash_stays(path: str) -> None:
    assert MASKER.mask_request_path(path) == path


@pytest.mark.parametrize("value", ["ab{cd", "ab}cd", "{", "{1}", "{a}{", "{a b}", "x{a}"])
def test_a_brace_does_not_show_a_named_secret(value: str) -> None:
    assert MASKER.mask_request_path(f"/reset/token={value}") == f"/reset/token={MASK}"


@pytest.mark.parametrize("value", ["{token}", "{token:path}", "{a}-{b}", "{_a1}"])
def test_a_route_template_keeps_its_placeholders(value: str) -> None:
    assert MASKER.mask_request_path(f"/reset/token={value}") == f"/reset/token={value}"


@pytest.mark.parametrize(("text", "shown"), [
    (f"postgresql://{USER}:p@{SECRET}@host/db", f"postgresql://{MASK}@host/db"),
    (f"at postgresql://{USER}:p@{SECRET}@x@host, next a@b", f"at postgresql://{MASK}@host, next a@b"),
    (f'{{"u":"https://{USER}:{SECRET}@host","m":"a@b"}}', f'{{"u":"https://{MASK}@host","m":"a@b"}}'),
    (f"https://{USER}:{SECRET}@host,c@d", f"https://{MASK}@host,c@d"),
])  # fmt: skip
def test_text_hides_a_password_that_holds_an_at_sign(text: str, shown: str) -> None:
    assert MASKER.mask_text(text) == shown


@pytest.mark.parametrize("value", [
    f"https%3A%2F%2F{USER}%3A{SECRET}%40host", f"next=postgresql%3a%2f%2f{USER}:{SECRET}@host%2Fdb",
])  # fmt: skip
def test_a_header_hides_an_encoded_url_with_credentials(value: str) -> None:
    assert MASKER.mask_header("x-original", [value]) == ([MASK], True)


@pytest.mark.parametrize("value", ["https%3A%2F%2Fhost%2Fa%20b", "50%", "a%20b%3Dc", "%E2%82%AC rates"])
def test_a_header_shows_an_encoded_value_without_credentials(value: str) -> None:
    assert MASKER.mask_header("x-original", [value]) == ([value], False)
