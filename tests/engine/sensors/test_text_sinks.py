"""The expression sink at the audit hook: which ``compile`` events are read, and how much of them."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import SensorLane, build_lane

SCAN = 16 * 1024


class Host(SimpleNamespace):
    """One lane on a recorded hook; ``fire`` raises an event inside a request with the query ``q=alice``."""

    lane: SensorLane
    journal: RuntimeJournal
    hooks: list[Any]

    def fire(self, *args: Any, query: bytes = b"q=alice", request_id: str = "r1", event: str = "compile") -> None:
        request = RequestInfo(request_id, "ctx", "GET", "/", None, 0, None, scope={"query_string": query})
        token = REQUEST.set(request)
        try:
            self.hooks[0](event, args)
        finally:
            REQUEST.reset(token)

    def rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.journal.records("security-sinks")]


@pytest.fixture
def host() -> Host:
    hooks: list[Any] = []
    journal = RuntimeJournal(sources=["security-sinks"])
    lane = build_lane(
        ("security-sinks",),
        journal,
        str,
        audit=AuditHub(hooks.append),
        request_values=True,
        context_id="ctx",
        owner=lambda _scope: "app:handler",
    )
    assert lane is not None
    lane.attach()
    return Host(lane=lane, journal=journal, hooks=hooks)


class CountedBytes(bytes):
    """Stands where a source must not be read."""


def test_an_evaluated_value_is_one_row_with_its_own_hash(host: Host) -> None:
    host.fire(b"'alice' + 'x'", "<string>")
    rows = host.rows()
    assert [(row["kind"], row["target"], row["parameter"], row["callSite"]) for row in rows] == [
        ("expression", "{q}", "q", "app:handler")
    ]
    assert rows[0]["positionUnknown"] is True
    assert rows[0]["parameterHash"] == rows[0]["rawHash"] != 0


def test_the_same_text_in_one_request_is_one_row(host: Host) -> None:
    for _ in range(3):
        host.fire(b"'alice'", "<string>")
    assert len(host.rows()) == 1


@pytest.mark.parametrize("filename", ["<unknown>", "<expr>", "<template>", "<frozen os>", "/srv/app.py", None])
def test_only_text_without_a_file_is_read(host: Host, filename: str | None) -> None:
    host.fire(b"'alice'", "<string>", request_id="r2")
    host.fire(b"'alice'", filename)
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_a_source_that_is_not_bytes_is_left_alone(host: Host) -> None:
    host.fire(b"'alice'", "<string>", request_id="r2")
    for source in (None, object(), CountedBytes(b"'alice'")):
        host.fire(source, "<string>")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_source_that_is_not_utf_8_is_still_matched(host: Host) -> None:
    host.fire(b"'\xff\xfe' + 'alice'", "<string>")
    assert [row["parameter"] for row in host.rows()] == ["q"]


def test_large_source_is_sliced_before_decoding(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine.sensors.sinks import values

    lengths: list[int] = []
    match: Callable[..., Any] = values.RequestValues.match

    def recorded(self: Any, info: Any, text: str, kind: Any) -> Any:
        lengths.append(len(text))
        return match(self, info, text, kind)

    monkeypatch.setattr(values.RequestValues, "match", recorded)
    host.fire(b"'alice'" + b" " * 5_000_000, "<string>")
    rows = host.rows()
    assert [(row["target"], row["redactedHash"]) for row in rows] == [(None, 0)]
    assert lengths == [4 * (SCAN + 1)]


def test_a_value_at_the_end_of_the_longest_whole_text_is_matched(host: Host) -> None:
    host.fire("é".encode() * (SCAN - 5) + b"alice", "<string>")
    assert [row["target"] for row in host.rows()] == ["{q}"]


def test_every_occurrence_past_the_reported_ones_keeps_no_text(host: Host) -> None:
    host.fire(b"alice " * 9, "<string>")
    assert [(row["target"], row["redactedHash"]) for row in host.rows()] == [(None, 0)]


def test_a_name_shaped_like_a_secret_is_masked_in_the_target(host: Host) -> None:
    name = "ghp_" + "a1B2" * 9
    host.fire(b"'alice'", "<string>", query=f"{name}=alice".encode())
    assert [(row["target"], row["parameter"]) for row in host.rows()] == [("{******}", "******")]


@pytest.mark.parametrize(
    "name",
    ["password", "passwd", "token", "api_key", "apiKey", "X-API-Key", "Cookie", "client_secret", "accessToken",
     "password_confirm", "passwordConfirm", "session_id", "credentials", "proxy-authorization", "user[password]"],
)  # fmt: skip
def test_a_credential_name_gives_no_row(host: Host, name: str) -> None:
    host.fire(b"'alice' + 'bobby'", "<string>", query=f"{name}=alice&q=bobby".encode())
    assert [(row["target"], row["parameter"]) for row in host.rows()] == [("{q}", "q")]


def test_a_credential_that_varies_does_not_confirm_another_parameter(host: Host) -> None:
    for position, held in enumerate(("first", "other")):
        source = f"'{held}' + 'alice'".encode()
        host.fire(source, "<string>", query=f"token={held}&q=alice".encode(), request_id=f"r{position}")
    first, second = host.rows()
    assert first["rawHash"] != second["rawHash"]
    assert first["parameterHash"] == second["parameterHash"]


@pytest.mark.parametrize("name", ["keyword", "author", "sort_key", "key", "tokenizer", "secretary", "monkey"])
def test_a_name_that_contains_part_of_a_credential_word_gives_a_row(host: Host, name: str) -> None:
    host.fire(b"'alice'", "<string>", query=f"{name}=alice".encode())
    assert [row["parameter"] for row in host.rows()] == [name]


def _caller(filename: str) -> Callable[..., None]:
    space: dict[str, Any] = {}
    exec(compile("def call(fire, *args): fire(*args)", filename, "exec"), space)
    return space["call"]


def _fire_from(host: Host, filename: str) -> None:
    request = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    token = REQUEST.set(request)
    try:
        _caller(filename)(host.hooks[0], "compile", (b"'alice'", "<string>"))
    finally:
        REQUEST.reset(token)


def test_library_generated_source_gives_no_row(host: Host) -> None:
    host.fire(b"'alice'", "<string>", request_id="r2")
    _fire_from(host, dataclasses.__file__)
    assert [row["requestId"] for row in host.rows()] == ["r2"]


@pytest.mark.parametrize("filename", ["/srv/app/dataclasses.py", "/venv/site-packages/sympy/parsing/parser.py"])
def test_text_evaluated_by_a_library_gives_a_row(host: Host, filename: str) -> None:
    _fire_from(host, filename)
    assert [row["parameter"] for row in host.rows()] == ["q"]


def test_generated_source_spends_no_check_budget(host: Host) -> None:
    host.fire(b"'nothing of the request'", "<string>")
    before = (host.lane.holder_status() or {})["checks"]
    _fire_from(host, dataclasses.__file__)
    assert (host.lane.holder_status() or {})["checks"] == before == 1


def test_sharpit_s_own_work_gives_no_row(host: Host) -> None:
    host.fire(b"'alice'", "<string>", request_id="r2")
    token = INTERNAL.set(True)
    try:
        host.fire(b"'alice'", "<string>")
    finally:
        INTERNAL.reset(token)
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_a_row_waits_for_no_lock_of_the_journal(host: Host) -> None:
    ring = host.lane.rows._rings["security-sinks"]
    host.fire(b"'alice'", "<string>")
    during = len(ring)
    host.lane.request_ended("r1")
    assert (during, len(ring)) == (0, 1)


def test_nothing_is_read_while_the_sensor_is_off(host: Host) -> None:
    host.fire(b"'alice'", "<string>", request_id="r2")
    host.lane.switch("security-sinks", False)
    host.fire(b"'alice'", "<string>")
    assert [row["requestId"] for row in host.rows()] == ["r2"]
