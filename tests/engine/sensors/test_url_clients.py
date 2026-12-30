"""The URL sinks watched by name inside a lane: which requests of httpx, httpx2 and aiohttp are read, and how."""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import Callable, Iterator
from functools import partial
from types import ModuleType, SimpleNamespace
from typing import Any, NamedTuple, cast
from urllib.parse import quote

import httpx
import pytest

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.sideeffects.service import _sinks_reason
from sharpit.engine.sensors import lane as lane_module
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import SensorLane, build_lane
from sharpit.engine.sensors.sinks import checks, clients
from sharpit.engine.sensors.sinks.values import RequestValues

CLIENTS = ("httpx", "httpx2", "aiohttp.connector", "aiohttp.client_reqrep", "yarl")
SYNC, ASYNC = "outbound URLs of httpx.Client", "outbound URLs of httpx.AsyncClient"
AIOHTTP = "outbound URLs of aiohttp.ClientSession"


def test_a_client_replaced_after_it_was_watched_is_a_gap_that_outlives_it(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.run(lambda: None)
    inner = httpx.Client.send
    before = host.lane.not_recorded()
    with monkeypatch.context() as patched:
        patched.setattr(httpx.Client, "send", lambda *args, **options: inner(*args, **options))
        during = host.lane.not_recorded()
        host.lane.keep_sources()
    assert before == []
    assert during == ["sinksOff"]
    assert host.lane.gaps == {"sinksOff": 1}


def _tools() -> list[str | None]:
    return [sys.monitoring.get_tool(tool_id) for tool_id in TOOL_IDS]


class Host(SimpleNamespace):
    """One lane on a recorded hook; ``run`` calls something inside a request with the query ``q=alice``."""

    lane: SensorLane
    journal: RuntimeJournal
    hooks: list[Any]

    def run(self, call: Callable[..., Any], *args: Any, query: bytes = b"q=alice", request_id: str = "r1") -> Any:
        self.lane.request_started()
        request = RequestInfo(request_id, "ctx", "GET", "/", None, 0, None, scope={"query_string": query})
        token = REQUEST.set(request)
        try:
            return call(*args)
        finally:
            REQUEST.reset(token)

    def rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.journal.records("security-sinks")]

    def targets(self) -> list[Any]:
        return [row["target"] for row in self.rows()]

    def status(self, label: str) -> Any:
        """The state of one watched client, or one that says it is not watched at all."""
        found = [status for status in self.lane.text_sinks() if status.label == label]
        return found[0] if found else SimpleNamespace(reason="not watched", waiting=(), unread=None, errors=None)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    monkeypatch.setattr(checks, "CHECK_GROUPS", ())  # they hold the same tool id
    monkeypatch.setattr(lane_module, "DRIVERS", ())  # and so does a database driver another test imported
    monkeypatch.delitem(sys.modules, "jinja2.environment", raising=False)
    for name in CLIENTS[1:]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    before = _tools()
    assert "sharpit" not in before, "an earlier test left its watch on"
    if before != [None, None]:
        pytest.skip(f"another tool holds the ids 3 and 4: {before}")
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


def _answer(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


def _get(url: str, **options: Any) -> None:
    with httpx.Client(transport=httpx.MockTransport(_answer), **options) as client:
        client.get(url)


def _get_async(url: str) -> None:
    async def get() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_answer)) as client:
            await client.get(url)

    asyncio.run(get())


@pytest.mark.parametrize("get", [_get, _get_async], ids=["sync", "async"])
def test_a_value_in_the_url_is_one_row(host: Host, get: Callable[[str], None]) -> None:
    # ported: SinkTextTests.urlsAreTheirOriginTheRedactedPathAndTheQueryKeysOnly
    host.run(get, "https://api.example.test:8443/orders/alice/42?next=alice&state=held-back#alice")
    assert [(row["kind"], row["target"], row["parameter"], row["callSite"]) for row in host.rows()] == [
        ("outbound URL", "https://api.example.test:8443/orders/{q}/{id}?next&state", "q", "app:handler")
    ]


def test_a_value_in_the_host_gives_a_row_without_a_target(host: Host) -> None:
    # ported: SinkTextTests.aValueInTheHostKeepsNoUrlTarget
    host.run(_get, "https://alice.example.test/orders")
    assert [(row["parameter"], row["target"]) for row in host.rows()] == [("q", None)]


def test_the_same_url_in_one_request_is_one_row(host: Host) -> None:
    for _ in range(3):
        host.run(_get, "http://up.test/alice")
    assert host.targets() == ["http://up.test/{q}"]


def test_a_url_without_a_request_value_gives_no_row(host: Host) -> None:
    host.run(_get, "http://up.test/other")
    host.run(_get, "http://up.test/alice", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


@pytest.mark.parametrize(
    "url",
    [
        "http://up.test/alice",
        "http://up.test/?q=alice",
        "https://up.test:8443/a%20b/alice?x=1&y=alice%2B1&z=a+b",
        "http://[::1]:8080/alice?k=v",
        "http://up.test/alice/%C3%A9?name=%C3%A9",
        "https://up.test/alice;sid=1?flag#fragment",
        "http://up.test/?next=x+alice",
    ],
    ids=["path", "query only", "escapes", "ipv6", "not ascii", "matrix", "plus"],
)
def test_a_url_is_compared_as_urllib_s_is(host: Host, url: str) -> None:
    host.run(host.hooks[0], "urllib.Request", (url, None, {}, "GET"))
    host.run(_get, url, request_id="r2")
    urllib_row, *client_rows = host.rows()
    assert [(row["rawHash"], row["target"]) for row in client_rows] == [(urllib_row["rawHash"], urllib_row["target"])]


def _stream(url: str) -> None:
    with httpx.Client(transport=httpx.MockTransport(_answer)) as client, client.stream("GET", url):
        pass


def _stream_async(url: str) -> None:
    async def stream() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_answer)) as client, client.stream("GET", url):
            pass

    asyncio.run(stream())


def _get_built(url: str) -> None:
    with httpx.Client(transport=httpx.MockTransport(_answer)) as client:
        client.send(client.build_request("GET", url))


GIVEN = {"get": _get, "async get": _get_async, "stream": _stream, "async stream": _stream_async}
NORMALIZED = {"URL object": lambda url: _get(httpx.URL(url)), "request built before": _get_built}  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType, reportUnknownVariableType]
CHANGED = {
    "dot segments": ("../admin/users", "http://up.test/p/../admin/users/z?k=v", "http://up.test/p/{q}/z?k"),
    "international host": ("b\u00fccher.test", "http://b\u00fccher.test/z", None),
    "default port": ("up.test:443", "https://up.test:443/z", None),
    "capitals in the host": ("Up.Test", "http://Up.Test/z", None),
    "not encoded": ("a bcd", "http://up.test/a bcd/z", "http://up.test/{q}/z"),
}


def _query(value: str) -> bytes:
    return f"q={quote(value)}".encode()


@pytest.mark.parametrize("change", CHANGED)
@pytest.mark.parametrize("call", GIVEN)
def test_a_url_given_as_text_is_compared_as_it_was_given(host: Host, call: str, change: str) -> None:
    value, url, target = CHANGED[change]
    host.run(host.hooks[0], "urllib.Request", (url, None, {}, "GET"), query=_query(value))
    host.run(GIVEN[call], url, query=_query(value), request_id="r2")
    assert [(row["requestId"], row["target"]) for row in host.rows()] == [("r1", target), ("r2", target)]


@pytest.mark.parametrize("change", CHANGED)
@pytest.mark.parametrize("call", NORMALIZED)
def test_a_url_made_before_the_call_is_compared_only_as_the_library_wrote_it(
    host: Host, call: str, change: str
) -> None:
    value, url, _ = CHANGED[change]
    host.run(NORMALIZED[call], url, query=_query(value))
    assert host.targets() == (["http://up.test/{q}/z"] if change == "not encoded" else [])


def test_a_value_only_the_given_text_holds_has_a_row_beside_the_other(host: Host) -> None:
    host.run(_get, "http://up.test/alice/p/../admin", query=b"q=alice&path=../admin")
    assert [(row["parameter"], row["target"]) for row in host.rows()] == [
        ("q", "http://up.test/{q}/admin"),
        ("path", "http://up.test/{q}/p/{path}"),
    ]


def test_a_url_the_library_changed_is_one_row_however_often_it_is_asked_for(host: Host) -> None:
    for _ in range(2):
        host.run(_get, "http://up.test:80/p/../a.b1", query=b"q=a.b1")
    assert host.targets() == ["http://up.test/{q}"]


@pytest.mark.parametrize("query", ["k=v", "next=http://up.test/"])
def test_a_relative_url_is_compared_as_given_and_keeps_no_target(host: Host, query: str) -> None:
    host.run(partial(_get, base_url="http://up.test/base/"), f"../admin/users?{query}", query=b"q=../admin")
    assert [(row["parameter"], row["target"]) for row in host.rows()] == [("q", None)]


class _Trap(str):
    """Text of the host's own class: to format or to search it would run the host's code."""

    def __format__(self, _spec: str) -> str:
        raise AssertionError("the host's code ran")

    def __contains__(self, _part: object) -> bool:
        raise AssertionError("the host's code ran")

    def startswith(self, *_args: Any) -> bool:
        raise AssertionError("the host's code ran")


def _stand_in(name: str, source: str, **names: Any) -> ModuleType:
    module = ModuleType(name)
    module.__dict__.update(names)
    exec(compile(source, f"/venv/site-packages/{name.replace('.', '/')}.py", "exec"), module.__dict__)
    return module


HTTPX = """
class Client:
    def send(self, request): return request
class AsyncClient:
    async def send(self, request): return request
"""


CALLER = HTTPX.replace(
    "return request",
    "return request\n    def request(self, url, made):\n        self.send(made)\n        return sys._getframe()",
    1,
)


@pytest.fixture
def ask(host: Host, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """Calls a stand-in for httpx with any object as the URL; what it sends is always ``made``."""
    names = {"__name__": "httpx._client", "Request": httpx.Request, "URL": httpx.URL, "sys": sys}
    stand_in = _stand_in("httpx", CALLER, **names)
    monkeypatch.setitem(sys.modules, "httpx", stand_in)
    host.lane.switch("security-sinks", False)
    host.lane.switch("security-sinks", True)
    return partial(host.run, stand_in.Client().request, query=b"q=../alice")


@pytest.mark.parametrize(
    ("given", "targets"),
    [
        ("http://up.test/p/../alice", ["http://up.test/p/{q}"]),
        ("http://us:er@up.test/p/../alice", ["http://up.test/p/{q}"]),
        ("//us:er@up.test/p/../alice", []),
        (_Trap("http://up.test/p/../alice"), []),
        (b"http://up.test/p/../alice", []),
        (None, []),
    ],
    ids=["text", "userinfo", "userinfo without a scheme", "own class of text", "bytes", "none"],
)
def test_only_a_plain_text_is_read_from_the_library_s_caller(
    host: Host, ask: Callable[..., Any], given: object, targets: list[str]
) -> None:
    ask(given, httpx.Request("GET", "http://up.test/"))
    assert host.targets() == targets
    left_out = type(given) is str and given.startswith("//")  # a text that may name a user is not compared
    assert host.lane.gaps["unread"] == left_out


@pytest.mark.parametrize(("between", "targets"), [(1, ["http://up.test/p/{q}"]), (2, [])])
def test_the_library_s_functions_are_read_two_calls_up(host: Host, between: int, targets: list[str]) -> None:
    source = "def get(url, between, send, made):\n    get(None, between - 1, send, made) if between else send(made)\n"
    library = _stand_in("httpx", source, __name__="httpx._api")
    made = httpx.Request("GET", "http://up.test/alice")
    host.run(library.get, "http://up.test/p/../alice", between, _Sender().send, made, query=b"q=../alice")
    assert host.targets() == targets


def test_a_caller_that_is_read_raises_no_error(host: Host, ask: Callable[..., Any]) -> None:
    ask(_Trap("http://up.test/p/../alice"), httpx.Request("GET", "http://up.test/"))
    assert host.status(SYNC).errors == 0


@pytest.mark.uncovered  # coverage reads the module's name itself
def test_a_module_name_of_the_host_s_own_type_runs_no_host_code(host: Host) -> None:
    caller = _stand_in("host", "def get(url, send, made):\n    send(made)\n", __name__=_Trap("httpx._api"))
    made = httpx.Request("GET", "http://up.test/")
    host.run(caller.get, "http://up.test/p/../alice", _Sender().send, made, query=b"q=../alice")
    assert host.status(SYNC).errors == 0


def test_a_text_the_library_did_not_change_is_compared_once(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []
    monkeypatch.setattr(clients, "_given_url", read.append)
    host.run(_get, "http://up.test/alice?k=v", query=b"q=../alice")
    host.run(_get, "http://up.test/p/../alice", query=b"q=../alice", request_id="r2")
    assert read == ["http://up.test/p/../alice"]


def test_a_variable_of_the_host_s_own_function_is_not_read(host: Host) -> None:
    def fetch(url: str) -> None:
        _Sender().send(httpx.Request("GET", "http://up.test/"))
        del url

    host.run(fetch, "http://up.test/p/../alice", query=b"q=../alice")
    host.run(_get, "http://up.test/p/../alice", query=b"q=../alice", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_the_library_s_variables_are_not_kept(host: Host, ask: Callable[..., Any]) -> None:
    kept: list[int] = []
    for on in (False, True):
        host.lane.switch("security-sinks", on)
        made = httpx.Request("GET", "http://up.test/")
        frame = ask("http://up.test/p/../alice", made)  # as long as a debugger holds the frame, so does Python 3.12
        kept.append(sys.getrefcount(made))
        del frame
    assert kept[1] == kept[0]


@pytest.mark.parametrize("url", ["../bob#../alice", "../" + "a" * 10_000 + "/../alice"], ids=["fragment", "long"])
def test_what_is_not_sent_of_a_relative_url_is_not_compared(host: Host, url: str) -> None:
    host.run(partial(_get, base_url="http://up.test/base/"), url, query=b"q=../alice")
    host.run(partial(_get, base_url="http://up.test/base/"), "../alice", query=b"q=../alice", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_a_path_parameter_found_later_is_compared_with_the_text_too(host: Host) -> None:
    def fetch() -> None:
        _get("http://up.test/bob")
        cast("RequestInfo", REQUEST.get()).scope["path_params"] = {"path": "../alice"}
        _get("http://up.test/p/../alice")

    host.run(fetch, query=b"q=other")
    assert host.targets() == ["http://up.test/p/{path}"]


def test_a_value_of_small_letters_is_compared_with_the_url_that_is_sent(host: Host) -> None:
    host.run(_get, "http://up.test/alice/../bob")  # the client drops "alice": it does not leave the application
    host.run(_get, "http://up.test/bob/../alice", request_id="r2")
    assert [(row["requestId"], row["target"]) for row in host.rows()] == [("r2", "http://up.test/{q}")]


def test_a_url_without_a_host_is_read_and_gives_no_row(host: Host) -> None:
    host.run(_Sender().send, httpx.Request("GET", "/orders/alice"))
    host.run(_Sender().send, httpx.Request("GET", "http://up.test/orders/alice"), request_id="r2")
    assert host.status(SYNC).unread == 0
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_userinfo_is_not_even_compared(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    texts: list[str] = []
    match: Callable[..., Any] = RequestValues.match

    def recorded(self: Any, info: Any, text: str, kind: Any) -> Any:
        texts.append(text)
        return match(self, info, text, kind)

    monkeypatch.setattr(RequestValues, "match", recorded)
    word = secrets.token_hex(8)
    host.run(_get, f"http://alice:{word}@up.test/alice")
    assert texts == ["http://up.test\x00/alice"]


def test_a_long_url_gives_a_row_without_a_target(host: Host) -> None:
    host.run(_get, "http://up.test/alice/" + "a" * 20_000)
    host.run(_get, "http://up.test/alice?k=" + "a" * 20_000, request_id="r2")
    host.run(_get, "http://up.test/" + "a" * 10_000 + "/alice?k=v", request_id="r3")
    assert [(row["requestId"], row["target"]) for row in host.rows()] == [("r1", None), ("r2", None)]


class _OwnRequest(httpx.Request):
    @property
    def __dict__(self) -> dict[str, Any]:  # pyright: ignore[reportIncompatibleVariableOverride]
        raise AssertionError("the host's code ran")


class _OwnUrl(httpx.URL):
    def __str__(self) -> str:
        raise AssertionError("the host's code ran")


class _Sender(httpx.Client):
    """Hands ``send`` whatever it is given, and never sends it."""

    def _send_handling_auth(self, request: Any, **_options: Any) -> httpx.Response:
        return httpx.Response(200)

    def _set_timeout(self, request: Any) -> None: ...

    def _build_request_auth(self, request: Any, auth: Any = None) -> Any: ...


def _with_url(url: object) -> httpx.Request:
    request = httpx.Request("GET", "http://up.test/")
    request.url = url  # pyright: ignore[reportAttributeAccessIssue]
    return request


def _moved_parts(fields: tuple[str, ...]) -> httpx.Request:
    """A request of a version that keeps the parts of a URL under other names."""

    class Parts(NamedTuple):
        first: str = "http"
        second: str = "alice"

    url = httpx.URL("http://up.test/alice")
    if fields:
        url._uri_reference = Parts()  # pyright: ignore[reportAttributeAccessIssue]
    else:
        del url._uri_reference
    return _with_url(url)


def _trapped(part: str) -> httpx.Request:
    url = httpx.URL("http://up.test:81/alice?k=v")
    url._uri_reference = url._uri_reference._replace(**{part: _Trap("alice")})
    return _with_url(url)


UNREAD: dict[str, Callable[[], object]] = {
    **{f"{part} of another type": partial(_trapped, part) for part in ("scheme", "host", "port", "path", "query")},
    "subclass": lambda: _OwnRequest("GET", "http://up.test/alice"),
    "other object": lambda: "http://up.test/alice",
    "none": lambda: None,
    "url subclass": lambda: _with_url(_OwnUrl("http://up.test/alice")),
    "url text": lambda: _with_url("http://up.test/alice"),
    "other parts": lambda: _moved_parts(("first", "second")),
    "no parts": lambda: _moved_parts(()),
}


@pytest.mark.parametrize("given", UNREAD)
def test_a_request_that_cannot_be_read_is_counted_and_runs_no_host_code(host: Host, given: str) -> None:
    sender = _Sender()
    host.run(sender.send, UNREAD[given]())
    unread = host.status(SYNC).unread
    host.run(sender.send, httpx.Request("GET", "http://up.test/alice"), request_id="r2")
    assert (unread, host.status(SYNC).unread, host.status(SYNC).errors) == (1, 1, 0)
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_the_reason_counts_the_urls_that_were_not_read(host: Host) -> None:
    host.run(_Sender().send, "http://up.test/alice")
    reason = _sinks_reason(True, True, host.lane.text_sinks())
    assert f"; {SYNC} (1 not checked: its request or URL is of another type or layout); {ASYNC}; " in reason


def test_a_send_outside_a_request_is_not_even_read(host: Host) -> None:
    sender = _Sender()
    sender.send("http://up.test/alice")  # pyright: ignore[reportArgumentType]
    outside = host.status(SYNC).unread
    host.run(sender.send, "http://up.test/alice")
    assert (outside, host.status(SYNC).unread) == (0, 1)


def test_nothing_is_read_while_the_sensor_is_off(host: Host) -> None:
    host.run(_get, "http://up.test/alice", request_id="r2")
    host.lane.switch("security-sinks", False)
    host.run(_get, "http://up.test/alice/again")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_a_row_waits_for_no_lock_of_the_journal(host: Host) -> None:
    ring = host.lane.rows._rings["security-sinks"]
    host.run(_get, "http://up.test/alice")
    during = len(ring)
    host.lane.request_ended("r1")
    assert (during, len(ring)) == (0, 1)


def test_a_function_renamed_in_one_client_leaves_the_other_watched(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    source = HTTPX.replace("async def send", "async def dispatch")
    monkeypatch.setitem(sys.modules, "httpx", _stand_in("httpx", source, Request=httpx.Request, URL=httpx.URL))
    host.lane.switch("security-sinks", False)
    host.lane.switch("security-sinks", True)
    host.run(sys.modules["httpx"].Client().send, httpx.Request("GET", "http://up.test/alice"))
    assert host.status(ASYNC).reason == "httpx.AsyncClient.send was not found"
    assert host.targets() == ["http://up.test/{q}"]


@pytest.fixture
def beside(host: Host) -> Iterator[Host]:
    """The host beside a tool that listens to handled exceptions, as the swallowed-exception gate of the plugin."""
    monitoring = sys.monitoring
    monitoring.use_tool_id(monitoring.DEBUGGER_ID, "debugger")
    try:
        monitoring.set_events(monitoring.DEBUGGER_ID, monitoring.events.EXCEPTION_HANDLED)
        yield host
    finally:
        monitoring.set_events(monitoring.DEBUGGER_ID, 0)
        monitoring.free_tool_id(monitoring.DEBUGGER_ID)


def test_a_coroutine_without_its_stand_in_is_a_gap_and_leaves_the_sync_client_watched(
    beside: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "httpx", _stand_in("httpx", HTTPX, Request=httpx.Request, URL=httpx.URL))
    beside.run(sys.modules["httpx"].Client().send, httpx.Request("GET", "http://up.test/alice"))
    assert beside.status(SYNC).reason is None
    assert "is a coroutine or a generator" in str(beside.status(ASYNC).reason)
    assert beside.targets() == ["http://up.test/{q}"]
    assert beside.lane.gaps["sinksOff"] == 1


@pytest.mark.parametrize("call", GIVEN)
def test_each_client_is_watched_beside_a_tool_that_handles_exceptions(beside: Host, call: str) -> None:
    beside.run(GIVEN[call], "http://up.test/alice")
    assert (beside.status(SYNC).reason, beside.status(ASYNC).reason) == (None, None)
    assert beside.targets() == ["http://up.test/{q}"]
    assert dict(beside.lane.gaps) == {}
    assert beside.lane.holder_status()["checks"] == 1  # once, also for the client that is not async


@pytest.mark.parametrize("change", CHANGED)
@pytest.mark.parametrize("call", ["async get", "async stream"])
def test_the_text_of_a_call_is_compared_beside_such_a_tool_too(beside: Host, call: str, change: str) -> None:
    value, url, target = CHANGED[change]
    beside.run(GIVEN[call], url, query=_query(value))
    assert beside.targets() == [target]


def _get_redirected(url: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        there = request.url.path == "/there/alice"
        return httpx.Response(200) if there else httpx.Response(302, headers={"location": "/there/alice"})

    async def get() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), follow_redirects=True) as client:
            assert (await client.get(url)).url.path == "/there/alice"

    asyncio.run(get())


def test_a_url_a_redirect_leads_to_is_seen_by_neither(beside: Host) -> None:
    beside.run(_get_redirected, "http://up.test/from/alice")
    assert beside.targets() == ["http://up.test/from/{q}"]


def test_a_subclass_that_replaces_the_stand_in_is_a_gap(beside: Host) -> None:
    class Inherits(httpx.AsyncClient): ...

    beside.run(_get_async, "http://up.test/alice")
    before = beside.lane.not_recorded()

    class Own(Inherits):
        def _build_request_auth(self, request: Any, auth: Any = None) -> Any: ...

    assert before == []
    assert beside.lane.not_recorded() == ["sinksOff"]
    assert Own.__name__ == "Own"  # alive until here


def test_a_send_replaced_while_its_stand_in_is_watched_is_a_gap(beside: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    beside.run(_get_async, "http://up.test/alice")
    before = beside.lane.not_recorded()

    async def send(*_args: Any, **_options: Any) -> httpx.Response:
        return httpx.Response(200)

    with monkeypatch.context() as patched:
        patched.setattr(httpx.AsyncClient, "send", send)
        during = beside.lane.not_recorded()
    assert before == []
    assert during == ["sinksOff"]


def test_httpx2_is_watched_from_the_request_after_its_import(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = host.status("outbound URLs of httpx2.Client").waiting
    names = {"Request": httpx.Request, "URL": httpx.URL}
    monkeypatch.setitem(sys.modules, "httpx2", _stand_in("httpx2", HTTPX, **names))
    host.run(sys.modules["httpx2"].Client().send, httpx.Request("GET", "http://up.test/alice"))
    assert waiting == ("httpx2",)
    assert host.targets() == ["http://up.test/{q}"]


YARL = """
class URL:
    __slots__ = ("_scheme", "_netloc", "_path", "_query")
    def __init__(self, *parts):
        self._scheme, self._netloc, self._path, self._query = parts
    def __str__(self):
        raise AssertionError("the library's code ran")
"""
REQREP = """
class ClientRequest:
    def __init__(self, url):
        self.url = url
    def __eq__(self, other):
        raise AssertionError("the library's code ran")
"""
SESSION = """
async def _request(str_or_url, connector, made):
    async def connect_and_send(req):
        return await connector.connect(req, [], None)
    return await connect_and_send(made)
"""
CONNECTOR = """
class BaseConnector:
    async def connect(self, req, traces, timeout):
        return req
"""


@pytest.fixture
def aiohttp(monkeypatch: pytest.MonkeyPatch, host: Host) -> Callable[..., None]:
    """Imports stand-ins for aiohttp and yarl; the call connects for a URL of the given parts, inside a request."""
    modules = {"yarl": YARL, "aiohttp.client_reqrep": REQREP, "aiohttp.connector": CONNECTOR}
    for name, source in modules.items():
        monkeypatch.setitem(sys.modules, name, _stand_in(name, source))

    def connect(*parts: object, request: object = None, **asked: Any) -> None:
        given = request or sys.modules["aiohttp.client_reqrep"].ClientRequest(sys.modules["yarl"].URL(*parts))
        connector = sys.modules["aiohttp.connector"].BaseConnector()
        host.run(lambda: asyncio.run(connector.connect(given, [], None)), **asked)

    return connect


def test_an_aiohttp_url_is_read_before_it_connects(host: Host, aiohttp: Callable[..., None]) -> None:
    word = secrets.token_hex(8)
    aiohttp("https", f"us:{word}@up.test:8443", "/a%20b/alice", "k=alice&flag=1")
    assert host.targets() == ["https://up.test:8443/a b/{q}?k&flag"]


def test_an_aiohttp_url_is_compared_as_the_session_was_given_it(host: Host, aiohttp: Callable[..., None]) -> None:
    del aiohttp
    session = _stand_in("aiohttp.client", SESSION)
    connector = sys.modules["aiohttp.connector"].BaseConnector()
    made = sys.modules["aiohttp.client_reqrep"].ClientRequest(sys.modules["yarl"].URL("http", "up.test", "/admin", ""))
    given = "http://up.test/p/../admin"
    host.run(lambda: asyncio.run(session._request(given, connector, made)), query=b"q=../admin")
    assert host.targets() == ["http://up.test/p/{q}"]


def test_an_aiohttp_host_that_holds_the_separator_gives_no_row(host: Host, aiohttp: Callable[..., None]) -> None:
    aiohttp("http", "up\0/alice", "/", "")
    aiohttp("http", "up.test", "/alice", "", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_an_aiohttp_path_that_holds_the_separator_is_compared_as_urllib_s_is(
    host: Host, aiohttp: Callable[..., None]
) -> None:
    aiohttp("http", "up.test", "/al\0ice", "k=v", query=b"q=al%00ice")
    aiohttp("http", "up.test", "/alice", "k=v", request_id="r2")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_an_aiohttp_redirect_gives_a_row_for_another_url_only(host: Host, aiohttp: Callable[..., None]) -> None:
    for path in ("/alice", "/alice", "/later/alice"):
        aiohttp("http", "up.test", path, "")
    assert host.targets() == ["http://up.test/{q}", "http://up.test/later/{q}"]


@pytest.mark.parametrize("given", ["other object", "other url", "url subclass", "other parts", 0, 1, 2, 3])
def test_an_aiohttp_request_that_cannot_be_read_is_counted(
    host: Host, aiohttp: Callable[..., None], given: str | int
) -> None:
    parts = ("http", "up.test", "/alice", "k=v")
    kind = sys.modules["aiohttp.client_reqrep"].ClientRequest
    unset = sys.modules["yarl"].URL.__new__(sys.modules["yarl"].URL)  # as a version that names its parts otherwise
    own = type("Own", (sys.modules["yarl"].URL,), {"_path": property(lambda _self: "/alice")})
    own_url = own.__new__(own)
    own_url._scheme, own_url._netloc, own_url._query = "http", "up.test", ""
    requests = {
        "other object": object(),
        "other url": kind("http://up.test/alice"),
        "url subclass": kind(own_url),
        "other parts": kind(unset),
        **{n: kind(sys.modules["yarl"].URL(*parts[:n], parts[n].encode(), *parts[n + 1 :])) for n in range(4)},
    }
    aiohttp(request=requests[given])
    aiohttp("http", "up.test", "/alice", "", request_id="r2")
    assert (host.status(AIOHTTP).unread, host.status(AIOHTTP).errors) == (1, 0)
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_an_aiohttp_call_outside_a_request_is_not_even_read(host: Host, aiohttp: Callable[..., None]) -> None:
    host.lane.request_started()
    asyncio.run(sys.modules["aiohttp.connector"].BaseConnector().connect(object(), [], None))
    outside = host.status(AIOHTTP).unread
    aiohttp(request=object())
    assert (outside, host.status(AIOHTTP).unread) == (0, 1)


def test_a_matcher_that_is_off_reads_no_url(host: Host) -> None:
    host.run(_get, "http://up.test/alice", request_id="r2")
    matcher = host.lane._matcher
    assert matcher is not None
    matcher.enabled = False
    host.run(_get, "http://up.test/alice/again")
    assert [row["requestId"] for row in host.rows()] == ["r2"]


def test_clients_are_not_watched_without_request_value_matching(host: Host) -> None:
    lane = build_lane(("security-sinks",), RuntimeJournal(), str, audit=AuditHub(lambda _hook: None), context_id="ctx")
    assert lane is not None
    watched = _tools()
    host.lane.detach()
    lane.attach()
    lane.request_started()
    without = _tools()
    lane.detach()
    assert (watched, without) == (["sharpit", None], [None, None])
