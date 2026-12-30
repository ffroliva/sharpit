"""Outgoing HTTP calls in the runtime journal: one event per call, no address or credential in it, and a host's call
that is the same with and without it."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import gc
import http.client
import importlib
import inspect
import json
import socket
import ssl
import sys
import threading
import time
import types
import unicodedata
import urllib.error
import urllib.request
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx
import pytest
import requests
import urllib3
import wrapt
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from tests.engine.vulns.loopback import Server, reply, serving

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture import outbound
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.outbound import OutboundRecorder
from sharpit.engine.capture.outbound_target import MAX_URL, method_of, target_of
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.epss import EpssClient
from sharpit.engine.collectors.vulns.osv import OsvClient
from sharpit.engine.collectors.vulns.provider_transport import ProviderTransport

TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # every call is plain HTTP: a default context costs httpx 0.6 s
HEAD_READ = threading.Event()  # the answer of ``/held`` sends its body only after this
BODY_SENT_NS: list[int] = []
SHORT_SECRET = "abcd" + "efghij"  # no rule tells it from a name
SLACK = "T0" + "AB12CD3/B0" + "EF45GH6/" + "x1Y2z3W4v5U6t7S8r9Q0p1O2"
TELEGRAM = "bot12" + "3456789:AA" + "Hk5-sdfGHJkl_876"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
OPTIONS: dict[str, Any] = {"enabled": "ON", "show_banner": False, "config_scan": False}


def _answer(handler: BaseHTTPRequestHandler) -> None:
    status, headers, body = 200, {}, b"ok"
    if handler.path.startswith("/drop"):
        handler.close_connection = True
        return
    if handler.path.startswith("/redirect"):
        status, headers = 302, {"Location": "/users"}
    elif handler.path.startswith("/error"):
        status = 503
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.flush()
    if handler.path.startswith("/held"):
        HEAD_READ.wait(10)
        BODY_SENT_NS.append(time.perf_counter_ns())
    handler.wfile.write(body)


@pytest.fixture(scope="module")
def server() -> Iterator[Server]:
    with serving() as serve:
        yield serve(_answer)


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry is process-wide: an app an earlier test never shut down would record here too."""
    monkeypatch.setattr(outbound, "_refs", ())
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


class Installed:
    def __init__(self, **options: Any) -> None:
        self.app = FastAPI()
        self.handle = install(self.app, **{**OPTIONS, **options})
        self.context = self.handle.context

    @property
    def events(self) -> list[dict[str, Any]]:
        journal = self.context.capture.journal
        assert journal is not None
        return [dict(event) for event in journal.records("rest-client")]

    @property
    def dropped(self) -> int:
        journal = self.context.capture.journal
        assert journal is not None
        return journal.status()["dropped"].get("rest-client", 0)


@pytest.fixture
def app() -> Iterator[Installed]:
    installed = Installed()
    try:
        yield installed
    finally:
        installed.handle.uninstall_capture()


def _httpx_sync(url: str) -> object:
    return httpx.get(url, follow_redirects=True, verify=TLS)


def _httpx_async(url: str) -> object:
    async def call() -> object:
        async with httpx.AsyncClient(follow_redirects=True, verify=TLS) as client:
            return await client.get(url)

    return asyncio.run(call())


def _urllib3_pool(url: str) -> object:
    parts = urllib3.util.parse_url(url)
    with urllib3.HTTPConnectionPool(parts.host or "", parts.port) as pool:
        return pool.request("GET", parts.path or "/")


CLIENTS: dict[str, Callable[[str], object]] = {
    "httpx.Client": _httpx_sync,
    "httpx.AsyncClient": _httpx_async,
    "requests": requests.get,
    "urllib3": lambda url: urllib3.PoolManager().request("GET", url),
    "urllib3-pool": _urllib3_pool,
    "urllib.request": urllib.request.urlopen,
}
every_client = pytest.mark.parametrize("client", CLIENTS)


@every_client
def test_a_call_is_one_event_whatever_it_goes_through(app: Installed, server: Server, client: str) -> None:
    # requests goes through urllib3 and http.client, a pool manager through its pool
    CLIENTS[client](f"{server.base_uri}/users")
    assert [event["clientType"] for event in app.events] == [client.removesuffix("-pool")]


@every_client
def test_a_redirect_is_the_same_call(app: Installed, server: Server, client: str) -> None:
    before = len(server.requests)
    CLIENTS[client](f"{server.base_uri}/redirect")
    assert len(server.requests) - before == 2
    assert [(event["path"], event["status"]) for event in app.events] == [("/redirect", 200)]


class _AiohttpUrl:
    """The two things read of a ``yarl.URL``: its text, and nothing else."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


def _aiohttp(monkeypatch: pytest.MonkeyPatch, status: int = 200) -> Any:
    """``aiohttp`` as ``ClientSession._request`` has it since 3.0: the library is no test dependency."""

    class ClientSession:
        def __init__(self, base_url: str | None = None) -> None:
            self._base_url = None if base_url is None else _AiohttpUrl(base_url)

        async def _request(self, method: str, str_or_url: object, **_options: object) -> object:
            await asyncio.sleep(0)
            return types.SimpleNamespace(status=status)

        def get(self, url: object, **options: object) -> Any:
            return self._request("GET", url, **options)

    package, module = types.ModuleType("aiohttp"), types.ModuleType("aiohttp.client")
    package.ClientSession = module.ClientSession = ClientSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aiohttp", package)
    monkeypatch.setitem(sys.modules, "aiohttp.client", module)
    return package


def test_an_aiohttp_call_is_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    aiohttp = _aiohttp(monkeypatch, status=204)
    app = Installed()
    try:
        asyncio.run(aiohttp.ClientSession("https://api.example.test").get("/users"))
        events = [(e["clientType"], e["method"], e["host"], e["path"], e["status"]) for e in app.events]
        assert events == [("aiohttp", "GET", "api.example.test", "/users", 204)]
    finally:
        app.handle.uninstall_capture()


@pytest.mark.parametrize("url", ["/us\ters", f" //{SHORT_SECRET}/users", f"/\t/{SHORT_SECRET}/users"])
def test_an_odd_address_is_seen_before_it_is_joined_to_the_base_of_a_session(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    aiohttp = _aiohttp(monkeypatch)
    app = Installed()
    try:
        asyncio.run(aiohttp.ClientSession("https://api.example.test").get(url))
        assert [(e["scheme"], e["host"], e["path"]) for e in app.events] == [("https", "{…}", "/{…}")]
    finally:
        app.handle.uninstall_capture()


# --- what an event holds ----------------------------------------------------------------------------------------------


def _all(app: Installed) -> str:
    """Every value of every event, as the journal stores it: before the masking of a read."""
    journal = app.context.capture.journal
    assert journal is not None
    window = journal.feed_window({"rest-client"}, 100)
    assert window.events
    return json.dumps([entry.event for entry in window.events])


def test_an_event_has_the_fields_of_a_call(app: Installed, server: Server) -> None:
    # ported: RecorderPublishingTests.restClientCallsPublishTheirAuthorityPathAndStatusButNoHeaders
    before = time.time_ns() // 1_000_000
    requests.post(f"{server.base_uri}/v1/users/42", data="x")
    (event,) = app.events
    assert before <= event.pop("epochMillis") <= time.time_ns() // 1_000_000
    assert event.pop("durationNanos") > 0
    assert 0 < event.pop("completedNanos") <= time.perf_counter_ns()
    assert event == {
        "source": "rest-client",
        "traceId": None,
        "requestId": None,
        "thread": threading.current_thread().name,
        "method": "POST",
        "scheme": "http",
        "host": f"127.0.0.1:{server.port}",
        "path": "/v1/users/{…}",
        "status": 200,
        "clientType": "requests",
        "failed": False,
        "cancelled": False,
        "failedOrSlow": False,
        "errorType": None,
        "codePathStamp": 0,
        "onEventLoop": None,
    }


@every_client
@pytest.mark.parametrize(
    ("path", "shape"),
    [
        (f"/services/{SLACK}", "/services/{…}/{…}/{…}"),
        (f"/{TELEGRAM}/sendMessage", "/{…}/sendMessage"),
        (f"/webhook/{SHORT_SECRET}", "/webhook/{…}"),
    ],
    ids=["slack", "telegram", "short"],
)
def test_a_secret_of_a_path_is_never_stored(app: Installed, server: Server, client: str, path: str, shape: str) -> None:
    CLIENTS[client](server.base_uri + path)
    assert app.events[0]["path"] == shape
    assert not [part for part in path.split("/") if part not in shape and part in _all(app)]


def test_no_other_part_of_a_call_is_stored(app: Installed, server: Server) -> None:
    parts = {name: f"{name}{TOKEN}" for name in ("user", "word", "query", "fragment", "header", "cookie", "body")}
    requests.post(
        f"http://{parts['user']}:{parts['word']}@127.0.0.1:{server.port}/users?q={parts['query']}#{parts['fragment']}",
        headers={"X-Api-Key": parts["header"]},
        cookies={"session": parts["cookie"]},
        data=parts["body"],
    )
    stored = _all(app)
    assert [name for name, secret in parts.items() if secret in stored] == []


def test_the_text_of_an_exception_is_not_stored(app: Installed) -> None:
    class Refused(Exception):
        pass

    def refuse(_request: httpx.Request) -> httpx.Response:
        raise Refused(TOKEN)

    with httpx.Client(transport=httpx.MockTransport(refuse), verify=TLS) as client, pytest.raises(Refused):
        client.get("https://api.example.test/users")
    assert [(e["failed"], e["status"], e["errorType"], e["failedOrSlow"]) for e in app.events] == [
        (True, None, "Refused", True)
    ]
    assert TOKEN not in _all(app)


# ported: RestClientAuthorityTests.keepsAnExplicitPortAndOtherwiseTheHostAlone
@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://stock:8443/items/1", ("https", "stock:8443", "/items/{…}")),
        ("http://stock/items", ("http", "stock", "/items")),
        ("https://API.Example.test", ("https", "api.example.test", "")),
        ("http://[::1]:8080/", ("http", "[::1]:8080", "/")),
        ("http://[fe80::1%25secretzone]/", ("http", "{…}", "/")),
        (f"https://{TOKEN}.example.test/", ("https", "{…}.example.test", "/")),
        ("https://hook-9f86d081884c7d65.example.test/", ("https", "{…}.example.test", "/")),
        ("https://ec2-10-0-0-12.example.test/", ("https", "ec2-10-0-0-12.example.test", "/")),
        ("http+unix://%2Fvar%2Frun%2Fdocker.sock/v1.44/images/json", ("http+unix", "{…}", "/{…}")),
        ("https://h/v1beta1/models/gpt-4o:chat;key=x", ("https", "h", "/v1beta1/models/{…}")),
        ("https://h/" + "users/" * 20, ("https", "h", "/users" * 12 + "/{…}")),
        ("file:///etc/passwd", None),
        ("data:text/plain,x", None),
        ("https://user:word@h.test/caf\u00e9/users?q=%20#%5c", ("https", "h.test", "/{…}/users")),
        ("https://h.test/a%20b%5c/users", ("https", "h.test", "/{…}/users")),
    ],
)
def test_the_address_is_kept_as_its_host_and_the_shape_of_its_path(
    url: str, target: tuple[str, str, str] | None
) -> None:
    assert target_of(url) == target


HIDDEN_ADDRESS = ("{…}", "/{…}")
ODD_CHARACTERS = {
    "backslash": "\\",
    "white-space": "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace()),
    "control": "".join(c for c in map(chr, range(sys.maxunicode + 1)) if unicodedata.category(c) == "Cc"),
    "format": "\u00ad\u200b\u200e\u2060\ufeff",  # a client may drop them from a host name
}


@pytest.mark.parametrize("characters", ODD_CHARACTERS.values(), ids=ODD_CHARACTERS)
@pytest.mark.parametrize(
    "address",
    [
        "{}https://h.test/users",
        "https:/{}/h.test/users",
        "https://{}h.test/users",
        "https://h.{}test/users",
        "https://user{}@h.test/users",
        "https://h.test{}/users",
        "https://h.test/us{}ers",
        "https://h.test/users{}",
        "https://h.test/users?q={}x",
        "https://h.test/users#{}x",
        "https://h.test/" + "users/" * MAX_URL + "{}",
    ],
    ids=["start", "slashes", "host", "label", "user", "authority", "path", "end", "query", "fragment", "long"],
)
def test_nothing_of_an_address_with_an_odd_character_is_shown(address: str, characters: str) -> None:
    targets = {character: target_of(address.replace("{}", character)) for character in characters}
    assert {c: target for c, target in targets.items() if target is None or target[1:] != HIDDEN_ADDRESS} == {}


@pytest.mark.parametrize(
    ("url", "scheme"),
    [
        ("https://jane.smith%40h.test/users", "https"),
        ("http://user:wo%72d@h.test/users", "http"),
        ("http://user%40x@[fe80::1%25zone]/users", "http"),
        (" WSS://h.test/users", "wss"),
        ("/\\h.test/users", "http"),
        ("h.test:80/a b", "http"),
    ],
)
def test_an_odd_address_keeps_a_known_scheme_and_nothing_else(url: str, scheme: str) -> None:
    assert target_of(url) == (scheme, *HIDDEN_ADDRESS)


@pytest.mark.parametrize("url", ["file:///a b", " file:///x", "file:///C:\\x", "file://a%20b/x", "data:text/plain,a b"])
def test_an_odd_address_of_another_protocol_is_no_call(url: str) -> None:
    assert target_of(url) is None


@pytest.mark.parametrize(
    ("url", "scheme"),
    [
        (f"/\\{SHORT_SECRET}/users", "http"),
        (f"\\\\{SHORT_SECRET}/users", "http"),
        (f"http:/\t/{SHORT_SECRET}/users", "http"),
        ("https://jane.smith%40h.invalid/", "https"),
        (f"http://h.invalid\\@{SHORT_SECRET}/users", "http"),
    ],
    ids=["slash-backslash", "backslashes", "tab", "percent", "backslash-user"],
)
def test_an_odd_address_that_urllib3_takes_is_recorded_without_its_text(
    app: Installed, monkeypatch: pytest.MonkeyPatch, url: str, scheme: str
) -> None:
    def no_server(*_args: object, **_options: object) -> None:
        raise socket.gaierror

    monkeypatch.setattr(socket, "getaddrinfo", no_server)
    manager = urllib3.PoolManager(retries=False, timeout=0.5)
    with pytest.raises(urllib3.exceptions.HTTPError):  # urllib3 finds no host in some of them
        manager.request("GET", url)
    assert [(e["scheme"], e["host"], e["path"]) for e in app.events] == [(scheme, *HIDDEN_ADDRESS)]


@pytest.mark.parametrize(
    "host",
    [
        "a1b2c3d4e.example.test",
        "9f86d081-884c7d65.example.test",
        "hook-k3x9q2zt.example.test",
        "dead-beef-cafe-0001.example.test",
        "dead_beef_cafe1.example.test",
        "1234567890.example.test",
        "abcdefghijabcdefghija.example.test",
    ],
)
def test_a_host_label_that_looks_like_an_identifier_is_hidden(host: str) -> None:
    assert target_of(f"https://{host}/") == ("https", "{…}.example.test", "/")


# names of the forms the cloud providers and an operator give, with made-up values
SHOWN_HOSTS = [
    "localhost", "127.0.0.1", "api2.example.test", "web01-eu-west-1.example.test", "db-primary-01.example.test",
    "s3.eu-west-1.amazonaws.com", "assets.s3.eu-central-1.amazonaws.com", "sqs.us-east-1.amazonaws.com",
    "ip-10-0-0-12.eu-west-1.compute.internal", "ec2-10-0-0-12.compute-1.amazonaws.com",
    "bedrock-runtime.us-east-1.amazonaws.com", "storage.googleapis.com", "europe-west1-docker.pkg.dev",
    "europe-west1-shop.cloudfunctions.net", "shopfiles.blob.core.windows.net", "shop-prod.azurewebsites.net",
    "redis-master-0.redis.default.svc.cluster.local", "db-fra1-12345.ondigitalocean.com", "api.example.test",
]  # fmt: skip
HIDDEN_HOSTS = [  # ordinary names too: the cost of the rule
    ("server01.example.test", "{…}.example.test"),
    ("worker12-eu.example.test", "{…}.example.test"),
    ("ec2-203-0-113-25.compute-1.amazonaws.com", "{…}.compute-1.amazonaws.com"),
    ("shop-7x9k2m4q-uc.a.run.app", "{…}.a.run.app"),
    ("orders-7d9f8b6c5-x2x4z.shop.svc.cluster.local", "{…}.shop.svc.cluster.local"),
    ("d111111abcdef8.cloudfront.net", "{…}.cloudfront.net"),
    ("a1b2c3d4e5.execute-api.eu-west-1.amazonaws.com", "{…}.execute-api.eu-west-1.amazonaws.com"),
    ("shop.c9akciq32rbd.eu-west-1.rds.amazonaws.com", "shop.{…}.eu-west-1.rds.amazonaws.com"),
    ("shop-1234567890.eu-west-1.elb.amazonaws.com", "{…}.eu-west-1.elb.amazonaws.com"),
]


@pytest.mark.parametrize(("host", "shown"), [*((host, host) for host in SHOWN_HOSTS), *HIDDEN_HOSTS])
def test_which_ordinary_host_names_are_shown(host: str, shown: str) -> None:
    assert target_of(f"https://{host}/") == ("https", shown, "/")


@pytest.mark.parametrize(
    ("read", "cut", "host", "path"),
    [
        ("", "@h.test/users", "{…}", "/{…}"),
        (f"-{SHORT_SECRET}", "k@h.test/users", "{…}", "/{…}"),
        (f".{SHORT_SECRET}:", "word@h.test/users", "{…}", "/{…}"),
        ("@", "h.test/users", "{…}", "/{…}"),
        ("@h.te", "st/users", "{…}", "/{…}"),
        ("@h.test:80", "80/users", "{…}", "/{…}"),
        ("@h.test/", "users", "h.test", "/{…}"),
        ("@h.test/users", SHORT_SECRET, "h.test", "/{…}"),
        ("@h.test/orders/users", f"{SHORT_SECRET}/x", "h.test", "/orders/{…}"),
        ("@h.test/users?q=x", SHORT_SECRET, "h.test", "/users"),
        ("@h.test/users#x", SHORT_SECRET, "h.test", "/users"),
        ("@h.test/users", "", "h.test", "/users"),
    ],
)
def test_nothing_of_a_part_that_was_cut_is_shown(read: str, cut: str, host: str, path: str) -> None:
    # the user information fills the address up to the limit, which falls between ``read`` and ``cut``
    url = "https://" + ("ab-" * MAX_URL)[: MAX_URL - len("https://") - len(read)] + read + cut
    assert target_of(url) == ("https", host, path)


@pytest.mark.parametrize(("method", "shown"), [("get", "GET"), ("PURGE" + SHORT_SECRET, "{…}"), (None, "{…}")])
def test_a_method_is_one_of_the_standard_ones(method: object, shown: str) -> None:
    assert method_of(method) == shown


# urllib3 takes an address without a scheme: "h.test/x" is host and path, "h:80/x" a scheme, "/x" a path without a host
MANAGER_ADDRESSES = [
    "h.test/cb?u=https://x",
    "h.test:81/users",
    "//h.test/users",
    "HTTP://h.test/users",
    f"{SHORT_SECRET}:8080/users",
    f"user:{SHORT_SECRET}@h.test/users",
    f"/{SHORT_SECRET}/users",
    "?q=https://x",
    "",
]


@pytest.mark.parametrize("url", MANAGER_ADDRESSES)
def test_a_pool_manager_and_the_event_read_the_same_host(url: str) -> None:
    parsed = urllib3.util.parse_url(url)
    target = target_of(outbound._of_pool_manager((None, "GET", url), {})[1])
    expected = parsed.host and parsed.host + (f":{parsed.port}" if parsed.port else "")
    assert (target and target.host) == expected


@pytest.mark.parametrize(
    ("url", "path"),
    [
        (f"{SHORT_SECRET}/orders", "/{…}/orders"),
        (f"{SHORT_SECRET}:8080/orders", "/{…}/orders"),
        (f"@{SHORT_SECRET}/orders", "/{…}/orders"),
        (f"{SHORT_SECRET}.x://y/orders", "/{…}//{…}/orders"),  # urllib3 reads no dot in a scheme
        (f"users?u=https://{SHORT_SECRET}/x", "/users"),
        (f"//{SHORT_SECRET}/orders", "//{…}/orders"),
        ("*", "/{…}"),
        (f"?{SHORT_SECRET}", "/"),
        ("", "/"),
    ],
)
def test_the_host_of_a_pool_is_its_own(app: Installed, server: Server, url: str, path: str) -> None:
    with urllib3.HTTPConnectionPool("127.0.0.1", server.port, retries=False) as pool, contextlib.suppress(Exception):
        pool.urlopen("GET", url)  # most of them urllib3 refuses: the call failed, and it is recorded
    assert [(event["host"], event["path"]) for event in app.events] == [(f"127.0.0.1:{server.port}", path)]
    assert SHORT_SECRET not in _all(app)


def test_a_pool_that_reaches_a_proxy_is_given_the_whole_address(app: Installed, server: Server) -> None:
    with urllib3.HTTPConnectionPool("127.0.0.1", server.port, retries=False) as proxy:
        proxy.urlopen("GET", f"http://h.test/users/{SHORT_SECRET}", assert_same_host=False)
    assert [(event["host"], event["path"]) for event in app.events] == [("h.test", "/users/{…}")]


def test_an_address_in_a_query_is_not_the_scheme_of_the_call(app: Installed, server: Server) -> None:
    urllib3.PoolManager().request("GET", f"127.0.0.1:{server.port}/users?u=https://x")
    assert [(event["host"], event["path"]) for event in app.events] == [(f"127.0.0.1:{server.port}", "/users")]


def _opened(url: str) -> None:
    urllib.request.urlopen(url).close()


def _through_an_adapter(url: str) -> None:
    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request: requests.PreparedRequest, *_args: Any, **_options: Any) -> requests.Response:
            response = requests.Response()
            response.status_code, response.url = 200, request.url or ""
            return response

        def close(self) -> None:
            pass

    session = requests.Session()
    session.mount(url.partition("//")[0], Adapter())
    session.get(url)


def _through_a_manager(url: str) -> None:
    manager = urllib3.PoolManager()
    with pytest.raises(urllib3.exceptions.LocationValueError):
        manager.request("GET", url)


@pytest.mark.parametrize(
    ("call", "url", "lost"),
    [
        (_opened, "data:text/plain,x", 0),
        (_opened, Path(__file__).as_uri(), 0),
        (_through_an_adapter, "ftp://h.test/x", 0),
        (_through_an_adapter, "http+docker://localhost/v1/info", 1),
        (_through_a_manager, f"/{SHORT_SECRET}/users", 1),
    ],
    ids=["data", "file", "ftp", "docker", "no-host"],
)
def test_a_call_that_cannot_be_described_is_lost_and_one_of_another_protocol_is_none(
    app: Installed, call: Callable[[str], None], url: str, lost: int
) -> None:
    call(url)
    assert app.events == []
    assert app.dropped == lost


# --- the end of a call and its outcome --------------------------------------------------------------------------------


@pytest.fixture
def held() -> Iterator[None]:
    HEAD_READ.clear()
    BODY_SENT_NS.clear()
    yield
    HEAD_READ.set()


@pytest.mark.usefixtures("held")
@pytest.mark.parametrize("client", ["requests", "urllib3", "urllib3-pool"])
def test_a_client_that_reads_the_body_ends_at_the_head(app: Installed, server: Server, client: str) -> None:
    observed = http.client.HTTPConnection.getresponse

    def getresponse(connection: http.client.HTTPConnection) -> http.client.HTTPResponse:
        response = observed(connection)
        HEAD_READ.set()
        return response

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(http.client.HTTPConnection, "getresponse", getresponse)
        CLIENTS[client](f"{server.base_uri}/held")
    (event,) = app.events
    assert event["completedNanos"] < BODY_SENT_NS[0]


@pytest.mark.usefixtures("held")
def test_a_streamed_body_is_not_read_and_not_counted(app: Installed, server: Server) -> None:
    with httpx.Client(verify=TLS) as client, client.stream("GET", f"{server.base_uri}/held") as response:
        assert not response.is_stream_consumed
        assert len(app.events) == 1  # the event is there before the body exists
        assert BODY_SENT_NS == []
        HEAD_READ.set()
        assert response.read() == b"ok"


@every_client
def test_an_error_status_is_an_answer(app: Installed, server: Server, client: str) -> None:
    # failedOrSlow of an answer from 400 on, as BootUI's recorder: urllib raises it, the others return it
    with contextlib.suppress(urllib.error.HTTPError):
        CLIENTS[client](f"{server.base_uri}/error")
    (event,) = app.events
    assert (event["status"], event["failed"], event["failedOrSlow"], event["errorType"]) == (503, False, True, None)


def test_a_slow_call_is_flagged(app: Installed, server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    # ported: RestClientTraceRecorderTests.flagsSlowCallsByThreshold
    requests.get(f"{server.base_uri}/users")
    monkeypatch.setattr(outbound, "SLOW_CALL_NANOS", 1)
    requests.get(f"{server.base_uri}/users")
    assert [event["failedOrSlow"] for event in app.events] == [False, True]


@every_client
def test_a_failed_call_raises_what_it_raised(app: Installed, server: Server, client: str) -> None:
    # ported: RestClientTraceInterceptorTests.recordsFailureAndRethrowsWhenExecutionThrows
    with pytest.raises(Exception) as raised:
        CLIENTS[client](f"{server.base_uri}/drop")
    (event,) = app.events
    assert (event["failed"], event["status"]) == (True, None)
    assert event["errorType"] == type(raised.value).__name__


def test_a_cancelled_call_is_recorded_as_cancelled(app: Installed) -> None:
    async def run() -> None:
        async def never(_request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(60)
            raise AssertionError

        async with httpx.AsyncClient(transport=httpx.MockTransport(never), verify=TLS) as client:
            task = asyncio.create_task(client.get("https://api.example.test/users"))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    (event,) = app.events
    assert (event["cancelled"], event["failed"], event["status"]) == (True, False, None)
    assert event["errorType"] == "CancelledError"


# --- whose call it is -------------------------------------------------------------------------------------------------


def _in_app(app: Installed, server: Server, **scope: Any) -> dict[str, Any]:
    """One request of the application that calls out from a thread and from the event loop."""

    @app.app.get("/sync")
    def sync() -> int:
        return requests.get(f"{server.base_uri}/users").status_code

    @app.app.get("/async")
    async def on_loop() -> int:
        async with httpx.AsyncClient(verify=TLS) as client:
            await client.get(f"{server.base_uri}/users")
        return requests.get(f"{server.base_uri}/users").status_code

    with TestClient(app.app) as client:
        assert client.get(scope["path"]).json() == 200
    journal = app.context.capture.journal
    assert journal is not None
    return dict(journal.records("http")[0])


def test_a_call_carries_the_request_it_ran_in(app: Installed, server: Server) -> None:
    # the test client is an httpx client itself: a call that stays in the process is none
    request = _in_app(app, server, path="/sync")
    assert [event["requestId"] for event in app.events] == [request["requestId"]]
    assert request["requestId"]


def test_a_call_says_whether_it_held_the_event_loop(app: Installed, server: Server) -> None:
    _in_app(app, server, path="/async")
    assert [(event["clientType"], event["onEventLoop"]) for event in app.events] == [
        ("httpx.AsyncClient", False),
        ("requests", True),
    ]


def test_a_call_in_a_worker_thread_did_not_hold_it(app: Installed, server: Server) -> None:
    _in_app(app, server, path="/sync")
    assert [event["onEventLoop"] for event in app.events] == [False]


def test_a_call_made_for_another_is_its_own(app: Installed, server: Server) -> None:
    class Fetched(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
            httpx.get(f"{server.base_uri}/token", verify=TLS)
            yield request

    httpx.get(f"{server.base_uri}/users", auth=Fetched(), verify=TLS)
    assert [event["path"] for event in app.events] == ["/token", "/users"]


def _call_same_httpx_sync(server: Server, where: str) -> None:
    token_url, orders_url = f"{server.base_uri}/token", f"{server.base_uri}/orders"
    done = False

    def on_request(request: httpx.Request) -> None:
        nonlocal done
        if request.url.path == "/orders" and not done:
            done = True
            client.get(token_url)

    def on_response(response: httpx.Response) -> None:
        nonlocal done
        if response.request.url.path == "/orders" and not done:
            done = True
            client.get(token_url)

    class SameClientAuth(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
            if request.url.path == "/orders":
                client.get(token_url)
            yield request

    hooks = (
        {"request": [on_request]}
        if where == "request-hook"
        else {"response": [on_response]}
        if where == "response-hook"
        else {}
    )
    auth = SameClientAuth() if where == "auth-flow" else None
    with httpx.Client(event_hooks=hooks, auth=auth, verify=TLS) as client:
        client.get(orders_url)


async def _call_same_httpx_async(server: Server, where: str) -> None:
    token_url, orders_url = f"{server.base_uri}/token", f"{server.base_uri}/orders"
    done = False

    async def on_request(request: httpx.Request) -> None:
        nonlocal done
        if request.url.path == "/orders" and not done:
            done = True
            await client.get(token_url)

    async def on_response(response: httpx.Response) -> None:
        nonlocal done
        if response.request.url.path == "/orders" and not done:
            done = True
            await client.get(token_url)

    class SameClientAsyncAuth(httpx.Auth):
        async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
            if request.url.path == "/orders":
                await client.get(token_url)
            yield request

    hooks = (
        {"request": [on_request]}
        if where == "request-hook"
        else {"response": [on_response]}
        if where == "response-hook"
        else {}
    )
    auth = SameClientAsyncAuth() if where == "auth-flow" else None
    async with httpx.AsyncClient(event_hooks=hooks, auth=auth, verify=TLS) as client:
        await client.get(orders_url)


@pytest.mark.parametrize("where", ["request-hook", "response-hook", "auth-flow"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_call_made_inside_a_call_of_the_same_httpx_client_is_its_own(
    app: Installed, server: Server, where: str, is_async: bool
) -> None:
    if is_async:
        asyncio.run(_call_same_httpx_async(server, where))
    else:
        _call_same_httpx_sync(server, where)
    assert [event["path"] for event in app.events] == ["/token", "/orders"]
    assert app.dropped == 0


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_an_httpx_auth_retry_or_redirect_still_counts_once(app: Installed, is_async: bool) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/orders" and "Authorization" not in request.headers:
            return httpx.Response(401)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "/users"})
        return httpx.Response(200)

    class RetryAuth(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
            response = yield request
            if response.status_code == 401:
                retry = httpx.Request(request.method, request.url, headers={"Authorization": "Bearer ok"})
                yield retry

    if not is_async:
        with httpx.Client(
            transport=httpx.MockTransport(handler), auth=RetryAuth(), follow_redirects=True, verify=TLS
        ) as client:
            assert client.get("https://api.example.test/orders").status_code == 200
            assert client.get("https://api.example.test/redirect").status_code == 200
    else:

        async def run() -> None:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), auth=RetryAuth(), follow_redirects=True, verify=TLS
            ) as client:
                assert (await client.get("https://api.example.test/orders")).status_code == 200
                assert (await client.get("https://api.example.test/redirect")).status_code == 200

        asyncio.run(run())

    assert calls == ["/orders", "/orders", "/redirect", "/users"]
    assert [(event["path"], event["status"]) for event in app.events] == [("/orders", 200), ("/redirect", 200)]


@pytest.mark.parametrize("how", ["get", "send", "during-redirect"])
def test_a_requests_response_hook_call_on_the_same_session_is_its_own(app: Installed, server: Server, how: str) -> None:
    session = requests.Session()
    done = False

    def on_response(response: requests.Response, *_args: Any, **_kwargs: Any) -> None:
        nonlocal done
        if done:
            return
        if how == "during-redirect" and not response.url.endswith("/users"):
            return
        done = True
        if how == "send":
            prepared = session.prepare_request(requests.Request("GET", f"{server.base_uri}/token"))
            session.send(prepared)
        else:
            session.get(f"{server.base_uri}/token")

    session.hooks["response"].append(on_response)
    target = "/redirect" if how == "during-redirect" else "/orders"
    response = session.get(f"{server.base_uri}{target}")
    assert response.status_code == 200
    assert [(event["path"], event["status"]) for event in app.events] == [("/token", 200), (target, 200)]
    assert app.dropped == 0


def test_a_requests_retry_and_wrapped_redirect_still_count_once(app: Installed, server: Server) -> None:
    # urllib3 retry adapter on 503 counts once
    retrying = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        max_retries=urllib3.Retry(total=1, status_forcelist=[503], raise_on_status=False)
    )
    retrying.mount("http://", adapter)
    before = len(server.requests)
    assert retrying.get(f"{server.base_uri}/error").status_code == 503
    assert len(server.requests) - before == 2

    # response hook retrying the exact same PreparedRequest counts once
    same_req = requests.Session()
    retried = False

    def retry_same(response: requests.Response, *_args: Any, **_kwargs: Any) -> requests.Response:
        nonlocal retried
        if not retried:
            retried = True
            return same_req.send(response.request)
        return response

    same_req.hooks["response"].append(retry_same)
    assert same_req.get(f"{server.base_uri}/orders").status_code == 200

    # redirect through a foreign wrapper on requests.Session.send still counts once
    with pytest.MonkeyPatch.context() as patch:  # undone before the application is uninstalled
        foreign = _Foreign("function")
        patch.setattr(requests.Session, "send", foreign.wrap)
        assert requests.Session().get(f"{server.base_uri}/redirect").status_code == 200
        assert foreign.calls == 2

    assert [(event["path"], event["status"]) for event in app.events] == [
        ("/error", 503),
        ("/orders", 200),
        ("/redirect", 200),
    ]


def test_a_task_that_outlives_a_call_is_not_a_part_of_it(app: Installed, server: Server) -> None:
    contexts: list[contextvars.Context] = []
    session = requests.Session()
    session.hooks["response"].append(lambda *_a, **_k: contexts.append(contextvars.copy_context()))
    session.get(f"{server.base_uri}/users")
    session.hooks["response"].clear()
    contexts[0].run(session.get, f"{server.base_uri}/orders")
    assert [event["path"] for event in app.events] == ["/users", "/orders"]


def test_a_context_that_outlives_a_call_does_not_keep_the_client(app: Installed) -> None:
    contexts: list[contextvars.Context] = []

    def answer(_request: httpx.Request) -> httpx.Response:
        contexts.append(contextvars.copy_context())
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(answer), verify=TLS) as client:
        client.get("https://api.example.test/users")
    alive = weakref.ref(client)
    del client
    gc.collect()
    assert [len(app.events), len(contexts)] == [1, 1]
    assert alive() is None


def test_a_context_that_outlives_a_call_does_not_keep_the_request(app: Installed, server: Server) -> None:
    contexts: list[contextvars.Context] = []
    request_refs: list[weakref.ref[Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        contexts.append(contextvars.copy_context())
        request_refs.append(weakref.ref(request))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(answer), verify=TLS) as client:
        client.get("https://api.example.test/users")
    alive_sync = weakref.ref(client)
    del client

    async def run_async() -> weakref.ref[Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), verify=TLS) as aclient:
            await aclient.get("https://api.example.test/users")
        return weakref.ref(aclient)

    alive_async = asyncio.run(run_async())

    def capture_requests(resp: requests.Response, *_a: Any, **_k: Any) -> None:
        contexts.append(contextvars.copy_context())
        request_refs.append(weakref.ref(resp.request))

    session = requests.Session()
    session.hooks["response"].append(capture_requests)
    session.get(f"{server.base_uri}/users")
    alive_session = weakref.ref(session)
    del session

    gc.collect()
    assert [len(app.events), len(contexts), len(request_refs)] == [3, 3, 3]
    assert [alive_sync(), alive_async(), alive_session()] == [None, None, None]
    assert [ref() for ref in request_refs] == [None, None, None]


def test_a_request_left_out_by_sampling_records_only_what_failed(app: Installed, server: Server) -> None:
    # BootUI: the condition of RestClientTraceRecorder.publish, context.sampled() || failedOrSlow
    info = RequestInfo("r1", app.context.context_id, "GET", "/", None, 0, None, sampled=False)
    token = REQUEST.set(info)
    try:
        requests.get(f"{server.base_uri}/users")
        requests.get(f"{server.base_uri}/error")
    finally:
        REQUEST.reset(token)
    assert [event["status"] for event in app.events] == [503]


# --- sharpit's own calls ----------------------------------------------------------------------------------------------


def test_sharpits_own_calls_are_not_recorded(app: Installed) -> None:
    with serving() as serve:
        own = serve(reply(b"{}"))
        OsvClient(own.base_uri, 5.0).vuln("GHSA-0000-0000-0000")
        EpssClient(own.base_uri, 5.0).scores(["CVE-2024-0001"])
        ProviderTransport(own.base_uri, {}, ScanDeadline(5.0)).get_json("/api/version", None, 1000, "version")
        assert len(own.requests) == 3
    assert app.events == []


# --- one call to a model is one event ---------------------------------------------------------------------------------


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Installed, trace.Tracer]]:
    provider = TracerProvider()
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    installed = Installed()
    try:
        with TestClient(installed.app):
            yield installed, provider.get_tracer("test")
    finally:
        installed.handle.uninstall_capture()


def _recorded(app: Installed) -> tuple[int, int]:
    journal = app.context.capture.journal
    assert journal is not None
    return len(journal.records("ai")), len(app.events)


@pytest.mark.parametrize("between", [False, True], ids=["direct", "through-another-span"])
@pytest.mark.parametrize("operation", ["chat", "embeddings"])
def test_a_call_to_a_model_is_the_ai_event_alone(
    traced: tuple[Installed, trace.Tracer], server: Server, operation: str, between: bool
) -> None:
    app, tracer = traced
    with (
        tracer.start_as_current_span("model", attributes={"gen_ai.operation.name": operation}),
        tracer.start_as_current_span("POST") if between else contextlib.nullcontext(),
    ):
        requests.get(f"{server.base_uri}/v1/chat/completions")
    assert _recorded(app) == (1, 0)


def test_a_call_of_a_tool_is_not_the_call_to_the_model(traced: tuple[Installed, trace.Tracer], server: Server) -> None:
    app, tracer = traced
    with (
        tracer.start_as_current_span("model", attributes={"gen_ai.operation.name": "chat"}),
        tracer.start_as_current_span("tool", attributes={"gen_ai.operation.name": "execute_tool"}),
    ):
        requests.get(f"{server.base_uri}/users")
    assert _recorded(app) == (2, 1)


def test_a_model_span_that_no_ai_event_comes_of_hides_nothing(
    traced: tuple[Installed, trace.Tracer], server: Server
) -> None:
    app, _ = traced
    other = TracerProvider().get_tracer("test")  # not the application's provider: sharpit does not see its spans
    with other.start_as_current_span("model", attributes={"gen_ai.operation.name": "chat"}):
        requests.get(f"{server.base_uri}/v1/chat/completions")
    assert _recorded(app) == (0, 1)


def test_a_call_in_a_span_carries_its_trace(traced: tuple[Installed, trace.Tracer], server: Server) -> None:
    app, tracer = traced
    with tracer.start_as_current_span("work") as span:
        requests.get(f"{server.base_uri}/users")
    assert app.events[0]["traceId"] == f"{span.get_span_context().trace_id:032x}"


# --- the wraps --------------------------------------------------------------------------------------------------------

ENTRIES = [
    (httpx.Client, "_send_handling_auth"),
    (httpx.AsyncClient, "_send_handling_auth"),
    (requests.Session, "send"),
    (urllib3.PoolManager, "urlopen"),
    (urllib3.HTTPConnectionPool, "urlopen"),
    (urllib.request.OpenerDirector, "open"),
    (http.client.HTTPConnection, "getresponse"),
]


def _entries() -> list[Any]:
    return [owner.__dict__[name] for owner, name in ENTRIES]


def _wrapped() -> list[bool]:
    return ["__sharpit_original__" in vars(entry) for entry in _entries()]


def test_uninstalling_restores_the_originals() -> None:
    before = _entries()
    app = Installed()
    assert all(_wrapped())
    app.handle.uninstall_capture()
    assert _entries() == before


def test_a_coroutine_function_stays_one(app: Installed) -> None:
    assert inspect.iscoroutinefunction(httpx.AsyncClient._send_handling_auth)


def test_an_application_dropped_without_a_shutdown_leaves_no_wrap() -> None:
    app = Installed(sql_trace_enabled=False)
    app.context.capture.outbound.disarm()  # what is dropped is this recorder, not the whole application
    recorder = OutboundRecorder(app.context)
    recorder.attach()
    assert all(_wrapped())
    app.context.capture.teardowns.clear()
    del recorder
    gc.collect()
    assert not any(_wrapped())


def test_two_applications_share_one_wrap(app: Installed, server: Server) -> None:
    once = _entries()
    second = Installed()
    try:
        assert _entries() == once
        requests.get(f"{server.base_uri}/users")  # outside a request it is no application's: both record it
        assert (len(app.events), len(second.events)) == (1, 1)
        _in_app(second, server, path="/sync")
        assert (len(app.events), len(second.events)) == (1, 2)
    finally:
        second.handle.uninstall_capture()
    requests.get(f"{server.base_uri}/users")
    assert (len(app.events), len(second.events)) == (2, 2)


def test_a_client_loaded_after_the_installation_is_covered(
    app: Installed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "aiohttp.py").write_text(
        "class ClientSession:\n"
        "    _base_url = None\n"
        "    async def _request(self, method, str_or_url, **options):\n"
        "        return type('Response', (), {'status': 200})\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "aiohttp", raising=False)
    try:
        session = importlib.import_module("aiohttp").ClientSession()
        asyncio.run(session._request("GET", "https://api.example.test/users"))
    finally:
        sys.modules.pop("aiohttp", None)
    assert [event["clientType"] for event in app.events] == ["aiohttp"]


class _Foreign:
    """Another tool's wrap of ``requests.Session.send``, as OpenTelemetry's instrumentations make them."""

    def __init__(self, kind: str) -> None:
        self.calls = 0
        original = requests.Session.__dict__["send"]

        def plain(session: Any, request: Any, **options: Any) -> Any:
            self.calls += 1
            return original(session, request, **options)

        def around(wrapped: Any, _instance: Any, args: Any, options: Any) -> Any:
            self.calls += 1
            return wrapped(*args, **options)

        self.wrap = {
            "function": functools.wraps(original)(plain),
            "bare-function": plain,
            "wrapt": wrapt.FunctionWrapper(original, around),
        }[kind]


@pytest.mark.parametrize("kind", ["function", "bare-function", "wrapt"])
def test_a_wrap_another_tool_makes_after_ours_survives(
    monkeypatch: pytest.MonkeyPatch, server: Server, kind: str
) -> None:
    monkeypatch.setattr(requests.Session, "send", requests.Session.__dict__["send"])  # restored after the test
    first = Installed()
    foreign = _Foreign(kind)
    monkeypatch.setattr(requests.Session, "send", foreign.wrap)
    requests.get(f"{server.base_uri}/users")
    assert (foreign.calls, len(first.events)) == (1, 1)
    first.handle.uninstall_capture()
    assert requests.Session.__dict__["send"] is foreign.wrap
    requests.get(f"{server.base_uri}/users")  # ours is still inside: it passes the call through
    assert (foreign.calls, len(first.events)) == (2, 1)
    second = Installed()
    try:
        requests.get(f"{server.base_uri}/users")
        assert (foreign.calls, len(second.events)) == (3, 1)
    finally:
        second.handle.uninstall_capture()


@pytest.mark.parametrize("kind", ["function", "bare-function"])
def test_a_wrap_another_tool_made_before_ours_survives(
    monkeypatch: pytest.MonkeyPatch, server: Server, kind: str
) -> None:
    foreign = _Foreign(kind)
    monkeypatch.setattr(requests.Session, "send", foreign.wrap)
    app = Installed()
    try:
        requests.get(f"{server.base_uri}/users")
        assert (foreign.calls, len(app.events)) == (1, 1)
    finally:
        app.handle.uninstall_capture()
    assert requests.Session.__dict__["send"] is foreign.wrap


def test_a_client_that_cannot_be_wrapped_is_not_observed_and_not_zero(
    monkeypatch: pytest.MonkeyPatch, server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    original = httpx.Client.__dict__["_send_handling_auth"]
    first = wrapt.FunctionWrapper(original, lambda wrapped, _instance, args, options: wrapped(*args, **options))
    monkeypatch.setattr(httpx.Client, "_send_handling_auth", first)
    app = Installed()
    try:
        assert httpx.get(f"{server.base_uri}/users", verify=TLS).status_code == 200
        assert app.events == []
        assert app.dropped == 1
        assert httpx.Client.__dict__["_send_handling_auth"] is first
        assert [r.getMessage() for r in caplog.records if "httpx.Client._send_handling_auth" in r.getMessage()]
    finally:
        app.handle.uninstall_capture()


def _instrumented(original: Any) -> Any:
    @functools.wraps(original)
    def instrumented(*args: Any, **options: Any) -> Any:
        return original(*args, **options)

    return instrumented


@pytest.mark.parametrize("how", ["restores-what-it-kept", "takes-the-outer-layer-off"])
def test_a_client_whose_wrap_was_taken_off_is_not_observed_until_it_is_wrapped_again(
    monkeypatch: pytest.MonkeyPatch, server: Server, how: str
) -> None:
    # the second is an uninstrumentation that knows its layer by a marker, which functools.wraps copied to ours
    original = httpx.Client.__dict__["_send_handling_auth"]
    monkeypatch.setattr(httpx.Client, "_send_handling_auth", _instrumented(original))
    app = Installed()
    try:
        observed = [outbound.observing(app.context)]
        wrapped = httpx.Client.__dict__["_send_handling_auth"]
        replacement = original if how == "restores-what-it-kept" else wrapped.__wrapped__
        monkeypatch.setattr(httpx.Client, "_send_handling_auth", replacement)
        httpx.get(f"{server.base_uri}/users", verify=TLS)
        assert app.events == []
        observed.append(outbound.observing(app.context))
        app.context.capture.outbound.attach()
        observed.append(outbound.observing(app.context))
        assert observed == [True, False, True]
        httpx.get(f"{server.base_uri}/users", verify=TLS)
        assert (len(app.events), app.dropped) == (1, 1)  # the calls between are missing: the source is incomplete
    finally:
        app.handle.uninstall_capture()


def test_requests_without_its_wrap_is_observed_through_urllib3(app: Installed, server: Server) -> None:
    pool = urllib3.HTTPConnectionPool
    with pytest.MonkeyPatch.context() as patch:  # undone before the application is uninstalled
        patch.setattr(requests.Session, "send", requests.Session.__dict__["send"].__wrapped__)
        requests.get(f"{server.base_uri}/users")
        assert [event["clientType"] for event in app.events] == ["urllib3"]
        assert outbound.observing(app.context)
        patch.setattr(pool, "urlopen", pool.__dict__["urlopen"].__wrapped__)
        assert not outbound.observing(app.context)


@pytest.mark.parametrize(("kind", "observed"), [("function", True), ("wrapt", True), ("bare-function", False)])
def test_a_wrap_around_ours_is_observed_when_it_names_what_it_wraps(app: Installed, kind: str, observed: bool) -> None:
    # a function that does not name it cannot be told from one that replaced ours
    ours = httpx.Client.__dict__["_send_handling_auth"]
    around = {
        "function": _instrumented(ours),
        "wrapt": wrapt.FunctionWrapper(ours, lambda wrapped, _instance, args, options: wrapped(*args, **options)),
        "bare-function": lambda *args, **options: ours(*args, **options),
    }[kind]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx.Client, "_send_handling_auth", around)
        assert outbound.observing(app.context) is observed


def test_an_error_of_the_capture_never_reaches_the_call(
    app: Installed, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ported: RestClientTraceInterceptorTests.neverDisruptsTheCallWhenCaptureFailsInternally
    def broken(_url: str) -> None:
        raise RuntimeError

    monkeypatch.setattr(outbound, "target_of", broken)
    assert requests.get(f"{server.base_uri}/users").status_code == 200
    assert app.events == []
    assert app.dropped == 1


def test_a_suspended_capture_records_nothing_until_it_resumes(app: Installed, server: Server) -> None:
    # ported: RestClientTraceRecorderTests.recordsNothingWhenPaused
    recorder = app.context.capture.outbound
    recorder.suspend()
    requests.get(f"{server.base_uri}/users")
    assert app.events == []
    recorder.resume()
    requests.get(f"{server.base_uri}/users")
    assert len(app.events) == 1


def test_nothing_is_wrapped_for_a_journal_that_does_not_take_the_source() -> None:
    # ported: RestClientTraceRecorderTests.recordsNothingWhenDisabled
    app = Installed(runtime_journal_sources=("http", "sql"))
    try:
        assert app.context.capture.outbound is None
        assert not any(_wrapped())
    finally:
        app.handle.uninstall_capture()
