"""The text sinks inside a lane: which ``compile`` events and Jinja2 calls are read, and how much of them."""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable, Iterator
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors import lane as lane_module
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import SensorLane, build_lane
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.clients import CLIENTS
from sharpit.engine.sensors.sinks.text import TEMPLATES, check_text
from sharpit.engine.sensors.sinks.values import fallback_name

SCAN = 16 * 1024
JINJA = "jinja2.environment"


def _tools() -> list[str | None]:
    return [sys.monitoring.get_tool(tool_id) for tool_id in TOOL_IDS]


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
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    monkeypatch.setattr(checks, "CHECK_GROUPS", ())  # they hold the same tool id
    monkeypatch.setattr(lane_module, "DRIVERS", ())  # and so does a database driver another test imported
    for watch in (watch for sink in (TEMPLATES, *CLIENTS) for watch in sink.watches):
        monkeypatch.delitem(sys.modules, watch.module, raising=False)  # else it would hold a tool id before the test
    before = _tools()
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
    yield Host(lane=lane, journal=journal, hooks=hooks)
    lane.detach()
    assert _tools() == before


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


# the names whose values BootUI does not hold (RequestValues.bridgeSensitiveName), compared without case
BOOTUI_NAMES = [
    "password", "passwd", "secret", "token", "apikey", "api-key", "api_key", "authorization", "proxy-authorization",
    "cookie", "PASSWORD", "passWord", "header:cookie",
]  # fmt: skip


@pytest.mark.parametrize(
    "name",
    [*BOOTUI_NAMES, "new_password", "passwords", "passwordConfirm", "password_confirm", "password1", "password$",
     "password%24", "password%zz", "password" + "_" * 60, "user[password]", "user%7Bpassword%7D", "user.password",
     "passphrase", "pwd", "clientSecret", "client_secret", "secrets", "tokens", "accessToken", "credential",
     "credentials", "cookies", "Cookie", "apiKey", "API_KEY", "x-api-key", "X-API-Key", "api+key", "api_keys",
     "secretkey", "secret_key", "accesskey", "access_key", "privatekey", "privateKey", "session", "sessions",
     "sessionid", "session_id", "sessionId", "jsessionid", "phpsessid", "sid", "auth", "auth_code", "jwt", "bearer",
     "password%ff", "q%zz"],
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


@pytest.mark.parametrize(
    "name",
    ["q", "expression", "template", "count", "passenger", "compass", "user[name]", "keyword", "keywords", "keyWord",
     "author", "authors", "sort_key", "sortKey", "key", "monkey", "tokenizer", "secretary", "sidebar", "csrftoken"],
)  # fmt: skip
def test_an_ordinary_name_gives_a_row(host: Host, name: str) -> None:
    host.fire(b"'alice'", "<string>", query=f"{name}=alice".encode())
    assert [row["parameter"] for row in host.rows()] == [name]


def test_an_ordinary_name_that_is_not_kept_gives_a_row(host: Host) -> None:
    host.fire(b"'alice'", "<string>", query=b"price$=alice")
    assert [row["parameter"] for row in host.rows()] == [fallback_name("price$")]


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


def test_a_text_too_short_to_hold_a_value_spends_no_check_budget(host: Host) -> None:
    host.fire(b"'nothing of the request'", "<string>")
    host.fire(b"1+1", "<string>")
    assert (host.lane.holder_status() or {})["checks"] == 1


def test_a_matcher_that_is_off_reads_no_value(host: Host) -> None:
    matcher = host.lane._matcher
    assert matcher is not None
    request = RequestInfo("r1", "ctx", "GET", "/", None, 0, None, scope={"query_string": b"q=alice"})
    rows = check_text(matcher, "template", "Hi alice", request)
    matcher.enabled = False
    assert [len(rows), len(check_text(matcher, "template", "Bye alice", request))] == [1, 0]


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


JINJA_SOURCE = """
class Environment:
    def from_string(self, source, globals=None):
        return source

    def compile_expression(self, source, undefined_to_none=True):
        return self.from_string([source])
"""


@pytest.fixture
def jinja(monkeypatch: pytest.MonkeyPatch, host: Host) -> Callable[..., Any]:
    """Imports a stand-in for Jinja2, starts a request as the capture does, and answers its ``Environment``."""
    held = _tools()
    assert "sharpit" not in held, "an earlier test left its watch on"
    if held != [None, None]:
        pytest.skip(f"another tool holds the ids 3 and 4: {held}")

    def load(source: str = JINJA_SOURCE) -> Any:
        module = ModuleType(JINJA)
        exec(compile(source, "/venv/site-packages/jinja2/environment.py", "exec"), module.__dict__)
        monkeypatch.setitem(sys.modules, JINJA, module)
        host.lane.request_started()
        return module.Environment()

    return load


def _in_request(call: Callable[..., Any], *args: Any, query: bytes = b"q=alice", request_id: str = "r1") -> Any:
    request = RequestInfo(request_id, "ctx", "GET", "/", None, 0, None, scope={"query_string": query})
    token = REQUEST.set(request)
    try:
        return call(*args)
    finally:
        REQUEST.reset(token)


def _template_status(host: Host) -> Any:
    return next(iter(host.lane.text_sinks()), None)


def test_a_template_library_imported_late_is_read_from_the_next_request(host: Host, jinja: Callable[..., Any]) -> None:
    environment = jinja()
    _in_request(environment.from_string, "Hi alice")
    assert [(row["kind"], row["target"], row["positionUnknown"]) for row in host.rows()] == [("template", "{q}", True)]


def test_the_request_that_imports_the_template_library_is_not_read_and_no_counter_tells(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.lane.request_started()
    module = ModuleType(JINJA)
    exec(JINJA_SOURCE, module.__dict__)
    monkeypatch.setitem(sys.modules, JINJA, module)
    before = host.lane.holder_status()
    _in_request(module.Environment().from_string, "Hi alice")
    assert host.rows() == []
    assert host.lane.holder_status() == before


def test_a_template_expression_is_one_row(host: Host, jinja: Callable[..., Any]) -> None:
    environment = jinja()
    _in_request(environment.compile_expression, "alice == 1")
    assert [row["kind"] for row in host.rows()] == ["template"]


def test_only_a_plain_string_is_read_as_a_template(host: Host, jinja: Callable[..., Any]) -> None:
    class Text(str):
        def __contains__(self, _part: object) -> bool:
            raise AssertionError("the host's code ran")

    environment = jinja()
    for source in (Text("Hi alice"), ["alice"], None):
        assert _in_request(environment.from_string, source) is source
    _in_request(environment.from_string, "Hi alice", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_a_template_outside_a_request_gives_no_row(host: Host, jinja: Callable[..., Any]) -> None:
    environment = jinja()
    environment.from_string("Hi alice")
    _in_request(environment.from_string, "Hi alice", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jinja2 imported before the lane is built, as another test file may have done."""
    module = ModuleType(JINJA)
    exec(JINJA_SOURCE, module.__dict__)
    monkeypatch.setitem(sys.modules, JINJA, module)


@pytest.mark.usefixtures("loaded")
def test_a_template_library_another_test_imported_hides_no_check(request: pytest.FixtureRequest) -> None:
    host, jinja = request.getfixturevalue("host"), request.getfixturevalue("jinja")
    _in_request(jinja().from_string, "Hi alice")
    assert [row["kind"] for row in host.rows()] == ["template"]


@pytest.mark.parametrize(
    ("call", "plain", "unread"),
    [
        ("from_string", True, 0),
        ("from_string", False, 1),
        ("compile_expression", True, 0),  # it hands from_string a syntax tree of the text already read
        ("compile_expression", False, 1),
    ],
)
def test_a_source_that_is_not_read_is_counted_once(
    host: Host, jinja: Callable[..., Any], call: str, plain: bool, unread: int
) -> None:
    class Text(str):
        pass

    environment = jinja()
    _in_request(getattr(environment, call), "Hi alice" if plain else Text("Hi alice"))
    assert _template_status(host).unread == unread


@pytest.mark.parametrize("call", ["from_string", "compile_expression"])
def test_a_template_outside_a_request_is_not_even_read(host: Host, jinja: Callable[..., Any], call: str) -> None:
    given = getattr(jinja(), call)
    given(["alice"])
    outside = _template_status(host).unread
    _in_request(given, ["alice"])
    assert (outside, _template_status(host).unread) == (0, 1)


def test_a_missing_template_library_is_waited_for(host: Host, jinja: Callable[..., Any]) -> None:
    del jinja
    host.lane.request_started()
    status = _template_status(host)
    assert status is not None
    assert (status.reason, status.waiting) == (None, (JINJA,))


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("class Environment:\n    pass", "jinja2.environment.Environment.from_string was not found"),
        (
            JINJA_SOURCE.replace("self, source, globals", "self, text, globals").replace(
                "return source", "return text"
            ),
            "jinja2.environment.Environment.from_string has no parameter named source",
        ),
    ],
)
def test_a_renamed_template_function_gives_a_reason(
    host: Host, jinja: Callable[..., Any], source: str, reason: str
) -> None:
    jinja(source)
    host.fire(b"'alice'", "<string>")
    status = _template_status(host)
    assert status is not None
    assert status.reason == reason
    assert [row["kind"] for row in host.rows()] == ["expression"]


def test_templates_are_not_watched_without_request_value_matching(jinja: Callable[..., Any], host: Host) -> None:
    lane = build_lane(("security-sinks",), RuntimeJournal(), str, audit=AuditHub(lambda _hook: None), context_id="ctx")
    assert lane is not None
    host.lane.detach()
    jinja()
    lane.attach()
    lane.request_started()
    unwatched = _tools()
    lane.detach()
    host.lane.attach()
    host.lane.request_started()
    assert (unwatched, "sharpit" in _tools()) == ([None, None], True)


def test_templates_are_not_read_while_the_sensor_is_off(host: Host, jinja: Callable[..., Any]) -> None:
    environment = jinja()
    _in_request(environment.from_string, "Hi alice", request_id="r2")
    host.lane.switch("security-sinks", False)
    _in_request(environment.from_string, "Hi alice")
    assert [row["requestId"] for row in host.rows()] == ["r2"]
    assert _tools() == [None, None]


def test_a_template_row_waits_for_no_lock_of_the_journal(host: Host, jinja: Callable[..., Any]) -> None:
    ring = host.lane.rows._rings["security-sinks"]
    environment = jinja()
    _in_request(environment.from_string, "Hi alice")
    during = len(ring)
    host.lane.request_ended("r1")
    assert (during, len(ring)) == (0, 1)
