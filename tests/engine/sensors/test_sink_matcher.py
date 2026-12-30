"""The security-sinks matcher: joins request context, holder and an injected ownership port; builds sink rows."""

from __future__ import annotations

import contextvars
import functools
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, NoReturn, cast, get_args

import pytest

from sharpit.engine.capture import frames
from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.collectors.sideeffects.store import Row, RowKey, _stands_alone
from sharpit.engine.sensors.sinks import (
    F_BUSY,
    F_SEEN,
    Match,
    RequestValues,
    SecuritySinksSensor,
    SinkMatcher,
    keyed_hash,
    unchecked,
)
from sharpit.engine.sensors.sinks.matcher import _KIND_LABELS
from sharpit.engine.sensors.sinks.values import _KIND_SALTS, MAX_VALUES, Kind
from sharpit.engine.sqltext import Dialect
from sharpit.fastapi import sink_ownership


def info(
    query: str = "",
    path: dict[str, Any] | None = None,
    request_id: str = "a" * 16,
    context_id: str = "ctx",
) -> RequestInfo:
    scope: dict[str, Any] = {"query_string": query.encode(), **({"path_params": path} if path is not None else {})}
    return RequestInfo(request_id, context_id, "GET", "/", None, 0, None, scope=scope)


@pytest.fixture(autouse=True)
def clean_context() -> Iterator[None]:
    req_token = REQUEST.set(None)
    int_token = INTERNAL.set(False)
    try:
        yield
    finally:
        REQUEST.reset(req_token)
        INTERNAL.reset(int_token)


def test_one_row_per_matched_parameter() -> None:
    REQUEST.set(info("a=alpha&b=bravo"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    text = "alpha/bravo"
    match = matcher.check(text, "file")
    assert match is not None
    rows = matcher.rows("file", match, text, target="/srv/out")
    assert [r["parameter"] for r in rows] == ["a", "b"]
    assert "alpha" not in repr(rows)
    assert "bravo" not in repr(rows)
    assert rows[0]["source"] == "security-sinks"
    assert rows[0]["kind"] == "file-path"
    assert rows[0]["target"] == "/srv/out"
    assert rows[0]["requestId"] == "a" * 16
    assert rows[0]["numeric"] is False
    assert rows[0]["rawHash"] == keyed_hash(text)
    assert rows[0]["redactedHash"] == keyed_hash(match.redacted) if match.redacted is not None else 0


def test_no_row_for_work_the_endpoint_does_not_own() -> None:
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: None)
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    assert match.names == ("file",)
    assert matcher.rows("file", match, text, None) == ()


def test_a_text_seen_before_publishes_no_second_row() -> None:
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    text = "/srv/report-q3.pdf"
    match1 = matcher.check(text, "file")
    assert match1 is not None
    rows1 = matcher.rows("file", match1, text, None)
    assert len(rows1) == 1
    match2 = matcher.check(text, "file")
    assert match2 is not None
    assert bool(match2.flags & F_SEEN)
    assert match2.redacted == match1.redacted
    rows2 = matcher.rows("file", match2, text, None)
    assert rows2 == ()


@pytest.mark.parametrize("case", ["off", "internal", "no_request", "other_context"])
def test_nothing_is_checked_when_off_internal_outside_a_request_or_for_another_context(case: str) -> None:
    on = case != "off"
    if case == "internal":
        INTERNAL.set(True)
    if case == "other_context":
        REQUEST.set(info("file=report-q3", context_id="other"))
    elif case != "no_request":
        REQUEST.set(info("file=report-q3", context_id="ctx"))
    matcher = SinkMatcher("ctx", on=on, owner=lambda scope: "")
    assert matcher.check("/srv/report-q3.pdf", "file") is None


def test_a_digits_only_value_is_flagged() -> None:
    # ported: RequestValuesSinksTests.aDigitsOnlyValueIsFlaggedSoTheEngineWaitsForConfirmation
    REQUEST.set(info("year=2024"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    text = "/srv/archive/2024/data"
    match = matcher.check(text, "file")
    assert match is not None
    rows = matcher.rows("file", match, text, None)
    assert len(rows) == 1
    assert rows[0]["numeric"] is True
    assert rows[0]["parameter"] == "year"


def test_the_same_text_hashes_alike_and_another_value_differently() -> None:
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")

    REQUEST.set(info("file=report-a", request_id="1" * 16))
    text1 = "/srv/report-a.pdf"
    match1 = matcher.check(text1, "file")
    assert match1 is not None
    rows1 = matcher.rows("file", match1, text1, None)
    assert len(rows1) == 1

    REQUEST.set(info("file=report-b", request_id="2" * 16))
    text2 = "/srv/report-b.pdf"
    match2 = matcher.check(text2, "file")
    assert match2 is not None
    rows2 = matcher.rows("file", match2, text2, None)
    assert len(rows2) == 1

    assert rows1[0]["redactedHash"] == rows2[0]["redactedHash"]
    assert rows1[0]["rawHash"] != rows2[0]["rawHash"]
    assert rows1[0]["redactedHash"] != 0
    assert rows1[0]["rawHash"] != 0


def test_an_owns_that_raises_publishes_nothing() -> None:
    def bad_owner(scope: Mapping[str, Any]) -> str | None:
        raise RuntimeError("boom")

    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=bad_owner)
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    assert match.names == ("file",)
    assert matcher.rows("file", match, text, None) == ()


def test_work_not_owned_never_hides_the_endpoints_later_row() -> None:
    owned = False
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "" if owned else None)
    text = "/srv/report-q3.pdf"

    match1 = matcher.check(text, "file")
    assert match1 is not None
    rows1 = matcher.rows("file", match1, text, None)
    assert rows1 == ()

    owned = True
    match2 = matcher.check(text, "file")
    assert match2 is not None
    assert not (match2.flags & F_SEEN)
    rows2 = matcher.rows("file", match2, text, None)
    assert len(rows2) == 1
    assert rows2[0]["parameter"] == "file"


def test_a_holder_that_raises_gives_a_not_checked_match(monkeypatch: pytest.MonkeyPatch) -> None:
    values = RequestValues()

    def raise_match(*args: Any, **kwargs: Any) -> Match:
        raise RuntimeError("match exploded")

    monkeypatch.setattr(values, "match", raise_match)
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, values=values, owner=lambda scope: "")
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    assert unchecked(match)
    assert bool(match.flags & F_BUSY)
    assert matcher.rows("file", match, text, None) == ()


def test_the_default_owns_publishes_nothing() -> None:
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True)
    sensor = SecuritySinksSensor(matcher)
    assert repr(sensor) == "SecuritySinksSensor()"
    assert sensor.name == "security-sinks"
    assert sensor.events == ("urllib.Request", "http.client.send", "compile")
    assert sensor.record("any", ()) == ()
    sensor.wipe()
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    assert match.names == ("file",)
    assert matcher.rows("file", match, text, None) == ()


def test_position_unknown_past_eight_spans() -> None:
    REQUEST.set(info("a=aaaa&b=bbbb"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "app:fn")
    text = "aaaa " * 8 + "bbbb"
    match = matcher.check(text, "file")
    assert match is not None
    rows = matcher.rows("file", match, text, target="/srv/out")
    by_param = {r["parameter"]: r["positionUnknown"] for r in rows}
    assert by_param["a"] is False
    assert by_param["b"] is True


def test_call_site_is_the_first_application_frame_without_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from tests.fastapi.test_sink_ownership import open_sink_path

    from fastapi import FastAPI
    from sharpit import install
    from sharpit.engine.sensors import audit

    monkeypatch.setattr(audit.hub, "_add_hook", lambda _hook: None)
    monkeypatch.setattr(audit.hub, "_installed", False)
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        state_dir=str(tmp_path / "state"),
        agent_sensors=("files", "security-sinks"),
        agent_security_sinks_request_values=True,
    )

    @app.get("/read/{name}")
    def read_path(name: str) -> str:
        open_sink_path(f"reports/{name}.csv")
        return name

    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            assert client.get("/read/quarterly").status_code == 200
    finally:
        handle.uninstall_capture()
        audit.hub.release()
    journal = handle.context.capture.journal
    assert journal is not None
    rows = journal.records("security-sinks")
    assert [r.get("callSite") for r in rows] == ["tests.fastapi.test_sink_ownership:open_sink_path"]


def test_the_call_site_comes_from_the_ownership_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError("first_application_frame was called")

    monkeypatch.setattr(frames, "first_application_frame", forbidden)

    def endpoint() -> tuple[Mapping[str, object], ...]:
        return matcher.rows("file", match, text, target="/srv/out")

    req = info("file=report-q3")
    assert req.scope is not None
    req.scope["endpoint"] = endpoint
    REQUEST.set(req)
    matcher = SinkMatcher("ctx", on=True, owner=sink_ownership.owner)
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    rows = endpoint()
    assert [r["callSite"] for r in rows] == [
        f"{__name__}:test_the_call_site_comes_from_the_ownership_walk.<locals>.endpoint"
    ]


def test_a_call_site_in_the_parent_greenlet_is_found_by_the_ownership_walk() -> None:
    greenlet = pytest.importorskip("greenlet")

    def helper(call: Callable[[], tuple[Mapping[str, object], ...]]) -> tuple[Mapping[str, object], ...]:
        child = greenlet.greenlet(call)
        child.gr_context = contextvars.copy_context()
        return cast("tuple[Mapping[str, object], ...]", child.switch())

    def endpoint(call: Callable[[], tuple[Mapping[str, object], ...]]) -> tuple[Mapping[str, object], ...]:
        return helper(call)

    req = info("file=report-q3")
    assert req.scope is not None
    req.scope["endpoint"] = endpoint
    REQUEST.set(req)
    matcher = SinkMatcher("ctx", on=True, owner=sink_ownership.owner)
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    rows = endpoint(functools.partial(matcher.rows, "file", match, text, "/srv/out"))
    assert [r["callSite"] for r in rows] == [
        f"{__name__}:test_a_call_site_in_the_parent_greenlet_is_found_by_the_ownership_walk.<locals>.helper"
    ]


def test_a_row_carries_its_epoch_millisecond_time() -> None:
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "app:fn")
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    before = time.time_ns() // 1_000_000
    rows = matcher.rows("file", match, text, target="/srv/out")
    after = time.time_ns() // 1_000_000
    assert len(rows) == 1
    at = rows[0]["at"]
    assert isinstance(at, int)
    assert before <= at <= after


def test_not_owned_work_publishes_no_row_and_takes_no_call_site(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError("first_application_frame was called")

    monkeypatch.setattr(frames, "first_application_frame", forbidden)
    REQUEST.set(info("file=report-q3"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: None)
    text = "/srv/report-q3.pdf"
    match = matcher.check(text, "file")
    assert match is not None
    assert matcher.rows("file", match, text, target="/srv/out") == ()


def test_sql_sink_row_size_matches_flat_walk() -> None:
    from sharpit.engine.capture.journal import _flat  # pyright: ignore[reportPrivateUsage]
    from sharpit.engine.sensors.audit import row_size

    for location in ("inside a literal", "outside a literal", None):
        for target in ("SELECT * FROM t WHERE x = '{x}'", None):
            row: dict[str, str | int | bool | None] = {
                "source": "security-sinks",
                "kind": "SQL text",
                "target": target,
                "parameter": "x",
                "location": location,
                "numeric": False,
                "bareLiteral": False,
                "crossesLiteral": False,
                "positionUnknown": location is None,
                "callSite": "app:fn",
                "at": 1_000_000,
                "requestId": "a" * 16,
                "rawHash": 11,
                "parameterHash": 33,
                "redactedHash": 22 if target is not None else 0,
            }
            assert row_size(row) == _flat(row)[1]


def test_check_sql_drops_target_on_partial_scan() -> None:

    matcher = SinkMatcher("ctx", on=True, owner=lambda _scope: "app:fn")
    pad = "SELECT * FROM t WHERE n = 'alice' AND c IN (" + "1," * 8200
    sql = f"{pad[: 16_384 - 6]}ORDERBYSECRETVALUE)"
    req = info("name=alice&sort=ORDERBYSECRETVALUE")
    rows = matcher.check_sql(sql, Dialect.POSTGRESQL, req)
    assert len(rows) == 1
    assert rows[0]["target"] is None


@pytest.mark.parametrize("case", ["partial", "overflow"])
def test_check_sql_skips_secret_pass_and_drops_target_when_not_kept(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from sharpit.engine.sensors.sinks import sql as sql_module

    calls: list[str] = []
    real_secret_spans = sql_module.secret_spans

    def spy_secret_spans(intake: Any, text: str) -> Any:
        calls.append(text)
        return real_secret_spans(intake, text)

    monkeypatch.setattr(sql_module, "secret_spans", spy_secret_spans)
    matcher = SinkMatcher("ctx", on=True, owner=lambda _scope: "app:fn")
    if case == "partial":
        sql = f"SELECT * FROM t WHERE n = 'alice' AND pad = '{'z' * 16_500}'"
    else:
        sql = "SELECT * FROM t WHERE " + " AND ".join(["n = 'alice'"] * 9)
    req = info("name=alice")
    rows = matcher.check_sql(sql, Dialect.POSTGRESQL, req)
    assert calls == []
    assert len(rows) == 1
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0
    assert rows[0]["location"] == "inside a literal"
    assert rows[0]["positionUnknown"] is False


def test_check_sql_drops_target_and_keeps_positions_after_per_request_render_budget() -> None:

    matcher = SinkMatcher("ctx", on=True, owner=lambda _scope: "app:fn")
    req = info("name=alice&sort=created_at", request_id="b" * 16)
    base = " AND ".join(f"c{i} = c{i + 1}" for i in range(1200))
    for idx in range(4):
        stmt = (f"SELECT /*{idx:04d}*/ * FROM t WHERE n = 'alice' AND {base}")[:16_384]
        rows = matcher.check_sql(stmt, Dialect.POSTGRESQL, req)
        assert len(rows) == 1
        assert rows[0]["target"] is not None
        assert rows[0]["redactedHash"] != 0

    over_prefix = "SELECT /*0004*/ * FROM t WHERE n = 'alice' AND "
    over_suffix = " ORDER BY created_at"
    over_stmt = f"{over_prefix}{base[: 16_384 - len(over_prefix) - len(over_suffix)]}{over_suffix}"
    assert len(over_stmt) == 16_384
    over_rows = matcher.check_sql(over_stmt, Dialect.POSTGRESQL, req)
    assert len(over_rows) == 2
    assert over_rows[0]["target"] is None
    assert over_rows[0]["redactedHash"] == 0
    assert over_rows[0]["location"] == "inside a literal"
    assert over_rows[1]["location"] == "outside a literal"

    short_rows = matcher.check_sql("SELECT * FROM t WHERE n = 'alice'", Dialect.POSTGRESQL, req)
    assert len(short_rows) == 1
    assert short_rows[0]["target"] is None
    assert short_rows[0]["redactedHash"] == 0
    assert short_rows[0]["location"] == "inside a literal"

    other_req = info("name=alice", request_id="c" * 16)
    other_rows = matcher.check_sql("SELECT * FROM t WHERE n = 'alice'", Dialect.POSTGRESQL, other_req)
    assert len(other_rows) == 1
    assert other_rows[0]["target"] is not None
    assert other_rows[0]["redactedHash"] != 0


def test_url_sink_row_size_matches_flat_walk() -> None:
    from sharpit.engine.capture.journal import _flat  # pyright: ignore[reportPrivateUsage]
    from sharpit.engine.sensors.audit import row_size

    for target in ("https://api.example.com/items/{q}?k", None):
        row: dict[str, str | int | bool | None] = {
            "source": "security-sinks",
            "kind": "outbound URL",
            "target": target,
            "parameter": "q",
            "location": None,
            "numeric": False,
            "bareLiteral": False,
            "crossesLiteral": False,
            "positionUnknown": False,
            "callSite": "app:fn",
            "at": 1_000_000,
            "requestId": "a" * 16,
            "rawHash": 11,
            "parameterHash": 33,
            "redactedHash": 22 if target is not None else 0,
        }
        assert row_size(row) == _flat(row)[1]


def test_security_sinks_sensor_subscribes_to_url_events_and_dedupes_across_many_urls() -> None:
    class FakeConn:
        def __init__(self, host: str, port: int) -> None:
            self.host = host
            self.port = port

    REQUEST.set(info("q=alice"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda _scope: "app:fn")
    sensor = SecuritySinksSensor(matcher)
    assert sensor.events == ("urllib.Request", "http.client.send", "compile")

    # Exceed MATCHED_HASHES (8) so dedupe relies on the sensor's bounded seen-set too
    for idx in range(12):
        url = f"HTTP://API.Example.COM:80/items/{idx}/alice?k=v#frag"
        first = tuple(sensor.record("urllib.Request", (url, None, {}, "GET")))
        second = tuple(
            sensor.record(
                "http.client.send",
                (FakeConn("api.example.com", 80), f"GET /items/{idx}/alice?k=v HTTP/1.1\r\nHost: x\r\n\r\n".encode()),
            )
        )
        assert len(first) == 1
        assert first[0]["kind"] == "outbound URL"
        assert first[0]["target"] == "HTTP://API.Example.COM:80/items/{id}/{q}?k"
        assert second == ()

    # Replay URL 0 past RequestValues' 8-entry seen ring: sensor._seen must suppress it without checking matcher
    checks_before = matcher.holder_status()["checks"]
    replayed_url = "HTTP://API.Example.COM:80/items/0/alice?k=v#frag"
    assert sensor.record("urllib.Request", (replayed_url, None, {}, "GET")) == ()
    assert matcher.holder_status()["checks"] == checks_before

    # After wipe(), both matcher and sensor._seen are cleared, so replaying URL 0 records again
    sensor.wipe()
    assert not sensor._seen  # pyright: ignore[reportPrivateUsage]
    assert matcher.holder_status()["requests"] == 1
    replayed_after_wipe = tuple(sensor.record("urllib.Request", (replayed_url, None, {}, "GET")))
    assert len(replayed_after_wipe) == 1
    assert matcher.holder_status()["requests"] == 2


def test_more_than_eight_spans_keeps_no_target() -> None:
    REQUEST.set(info("q=alice"))
    sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
    repeated = "/".join(["alice"] * 9)
    rows = sensor.record("urllib.Request", (f"https://api.example.com/{repeated}?k=1", None, {}, "GET"))
    assert len(rows) == 1
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0
    assert rows[0]["positionUnknown"] is False


def test_publish_url_fails_closed_when_parsed_text_differs_from_matched_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine.sensors.sinks import matcher as matcher_module

    monkeypatch.setattr(matcher_module, "url_match_text", lambda _raw: "http://h.example\x00/a/alice\x00k=1")
    req = RequestInfo("r-mismatch", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(req)
    try:
        sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda _s: "app:fn"))
        rows = sensor.record("urllib.Request", ("http://h.example/other/alice?k=1", None, {}, "GET"))
    finally:
        REQUEST.reset(token)

    assert len(rows) == 1
    assert rows[0]["target"] is None
    assert rows[0]["redactedHash"] == 0


def _confirmed(*requests: tuple[str, str]) -> set[str]:
    """The parameters two or more requests, each a query and the file path it opens, confirm in the store."""
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    store_rows: dict[str, Row] = {}
    for number, (query, text) in enumerate(requests):
        request = info(query, request_id=f"{number:016x}")
        match = matcher.check(text, "file", request)
        assert match is not None
        for row in matcher.rows("file", match, text, match.redacted, request):
            name = str(row["parameter"])
            key = RowKey("route", "GET /", "security-sinks", "file-path", str(row["target"]), "", None, name)
            store_rows.setdefault(f"{name} {row['target']}", Row(key)).add(row, request.id, lambda: 1)
    return {row.key.parameter or "" for row in store_rows.values() if row.confirmed()}


# ported: RequestValuesSinksTests.twoAssessmentRequestsOpeningAPathWithDifferentValuesShareTheRedactedHashSoTheyConfirm
def test_two_requests_opening_a_path_with_different_values_confirm_the_parameter() -> None:
    assert _confirmed(("name=FileName", "/srv/FileName"), ("name=SafeText", "/srv/SafeText")) == {"name"}


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        pytest.param(("a=alpha&b=bravo", "alpha/bravo"), ("a=alpha&b=delta", "alpha/delta"), {"b"}, id="other"),
        pytest.param(("a=alpha&b=bravo", "alpha/bravo"), ("a=gamma&b=delta", "gamma/delta"), {"a", "b"}, id="both"),
        pytest.param(
            ("path=docs/report&name=report", "/srv/docs/report"),
            ("path=logs/report&name=report", "/srv/logs/report"),
            {"path"},
            id="constant-inside-another",
        ),
        pytest.param(
            ("path=docs/report&name=report", "/srv/docs/report"),
            ("path=docs/errors&name=errors", "/srv/docs/errors"),
            {"path", "name"},
            id="varying-inside-another",
        ),
        pytest.param(
            ("path=docs/report&file=report.txt", "/srv/docs/report.txt"),
            ("path=docs/errors&file=errors.txt", "/srv/docs/errors.txt"),
            {"path", "file"},
            id="varying-only-where-two-overlap",
        ),
        pytest.param(
            ("sort=user_name&field=name", "row.user_name"),
            ("sort=user_name&field=user", "row.user_name"),
            set[str](),
            id="same-text",
        ),
        pytest.param(
            ("tag=alpha&tag=bravo&dir=docs", "docs/alpha/bravo"),
            ("tag=alpha&tag=bravo&dir=logs", "logs/alpha/bravo"),
            {"dir"},
            id="constant-given-twice",
        ),
        pytest.param(
            ("tag=alpha&tag=bravo&dir=docs", "docs/alpha/bravo"),
            ("tag=alpha&tag=delta&dir=docs", "docs/alpha/delta"),
            {"tag"},
            id="varying-given-twice",
        ),
        pytest.param(
            ("tag=alpha&tag=bravo&tag=gamma&tag=delta&dir=docs", "docs/alpha/bravo/gamma/delta"),
            ("tag=alpha&tag=bravo&tag=gamma&tag=sigma&dir=docs", "docs/alpha/bravo/gamma/sigma"),
            {"tag"},
            id="varying-given-as-often-as-texts-are-remembered",
        ),
    ],
)
def test_a_parameter_is_confirmed_only_when_it_varies(
    first: tuple[str, str], second: tuple[str, str], expected: set[str]
) -> None:
    assert _confirmed(first, second) == expected


def test_every_sink_kind_has_a_repeat_key_and_a_label() -> None:
    kinds = set(get_args(Kind))
    assert set(_KIND_SALTS) == kinds
    assert set(_KIND_LABELS) == kinds
    assert len(set(_KIND_SALTS.values())) == len(kinds)


@pytest.mark.parametrize(
    ("query", "parameters"),
    [("token=plainword", []), ("token=plainword&q=alpha", ["q"]), ("token=plainword&session_id=alpha", ["session_id"])],
)
def test_a_credential_parameter_gives_no_sql_row_and_its_value_is_redacted(query: str, parameters: list[str]) -> None:
    # adapted from: RequestValues.bridgeSensitiveName
    req = info(query)
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    rows = matcher.check_sql("SELECT * FROM t WHERE a = 'plainword' AND b = 'alpha'", Dialect.POSTGRESQL, req)
    assert [row["parameter"] for row in rows] == parameters
    assert "plainword" not in repr(rows)


def test_a_credential_only_statement_spends_no_masking_budget() -> None:
    req = info("token=plainword&q=alpha")
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    for i in range(20):
        matcher.check_sql(f"SELECT 'plainword', {i}, '{'x' * 8000}'", Dialect.POSTGRESQL, req)
    rows = matcher.check_sql("SELECT * FROM t WHERE b = 'alpha'", Dialect.POSTGRESQL, req)
    assert [row["target"] for row in rows] == ["SELECT * FROM t WHERE b = '{q}'"]


_NEEDLES = ", ".join(["'needle'"] * 8)


@pytest.mark.parametrize(
    ("credentials", "before", "last"),
    [
        ("&".join(f"token=secret{i:02d}" for i in range(MAX_VALUES)), [], "SELECT 'alice'"),
        ("token=needle", [], f"SELECT 'alice', {_NEEDLES}"),
        ("token=needle", [f"SELECT 'needle', {i % 10}" for i in range(300)], "SELECT 'alice'"),
    ],
    ids=["the values held", "the places of a text", "the checks of a request"],
)
def test_a_held_credential_takes_room_from_another_parameter(credentials: str, before: list[str], last: str) -> None:
    # adapted from: RequestValues.bridgeSensitiveName: BootUI holds no credential, so each of these gives a row there
    shown: list[list[object]] = []
    for query in (f"{credentials}&q=alice", "q=alice"):
        matcher, req = SinkMatcher("ctx", on=True, owner=lambda scope: ""), info(query)
        for statement in before:
            matcher.check_sql(statement, Dialect.POSTGRESQL, req)
        rows = matcher.check_sql(last, Dialect.POSTGRESQL, req)
        shown.append([row["parameter"] for row in rows if _stands_alone(row)])
    assert shown == [[], ["q"]]


@pytest.mark.parametrize(
    ("query", "parameters"),
    [("api_key=plainword", []), ("api_key=plainword&q=alpha", ["q"]), ("api_key=plainword&auth=alpha", ["auth"])],
)
def test_a_credential_parameter_gives_no_url_row(query: str, parameters: list[str]) -> None:
    # adapted from: RequestValues.bridgeSensitiveName
    REQUEST.set(info(query))
    sensor = SecuritySinksSensor(SinkMatcher("ctx", on=True, owner=lambda scope: ""))
    rows = sensor.record("urllib.Request", ("http://example.test/plainword/alpha", None, {}, "GET"))
    assert [row["parameter"] for row in rows] == parameters
    assert "plainword" not in repr(rows)


def test_a_match_the_endpoint_does_not_own_and_an_internal_error_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: RequestValues.callerRequest (:1466-1496), which counts the work it refuses
    req, values = info("q=alpha"), RequestValues()
    matcher = SinkMatcher("ctx", on=True, values=values, owner=lambda scope: None)
    matcher.check_sql("SELECT 'alpha'", Dialect.POSTGRESQL, req)
    assert matcher.holder_status()["refusedHandoff"] == 1

    def broken(*_args: Any) -> NoReturn:
        raise RuntimeError

    monkeypatch.setattr(values, "match", broken)
    matcher.check("SELECT 'alpha'", "sql", req)
    assert matcher.holder_status()["errors"] == 1


def test_an_unowned_match_of_a_credential_parameter_is_no_gap() -> None:
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: None)
    matcher.check_sql("SELECT 'plainword'", Dialect.POSTGRESQL, info("token=plainword"))
    assert matcher.holder_status()["refusedHandoff"] == 0


@pytest.mark.parametrize("kind", ["sql", "url", "file"])
def test_a_parameter_name_with_a_colon_is_shown_whole(kind: Kind) -> None:
    REQUEST.set(request := info("filter:name=alpha"))
    matcher = SinkMatcher("ctx", on=True, owner=lambda scope: "")
    if kind == "sql":
        rows = matcher.check_sql("SELECT * FROM t WHERE b = 'alpha'", Dialect.POSTGRESQL, request)
        target = "SELECT * FROM t WHERE b = '{filter:name}'"
    elif kind == "url":
        rows = SecuritySinksSensor(matcher).record("urllib.Request", ("http://example.test/x/alpha", None, {}, "GET"))
        target = "http://example.test/x/{filter:name}"
    else:
        match = matcher.check("x/alpha", "file")
        assert match is not None
        target = "x/{filter:name}"
        rows = matcher.rows("file", match, "x/alpha", match.redacted)
    assert [(row["parameter"], row["target"]) for row in rows] == [("filter:name", target)]
