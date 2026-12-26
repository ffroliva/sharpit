"""Budgets of the text and client sinks: what the security-sinks sensor adds to a ``compile`` audit event, a template
source, or a URL given to httpx or aiohttp.

Every import raises the event, so an ignored one is timed with 32 request values held and outside a request. One child
interpreter times the sensor on against off, alternating round by round. See docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
from tests.overhead import Paired, check_budget, skip_under_coverage

EVENTS = 2_000
ROUNDS = 15
MATCHED = 20
IGNORED_EVENT_BUDGET = 6.0e-6  # at most the processes-sensor budget, as for an ignored URL event
UNMATCHED_EVENT_BUDGET = 7.5e-6  # as an outbound URL compared with 32 values: the same comparison
MATCHED_EVENT_BUDGET = 120.0e-6  # as a matched outbound URL: one row, handed over
UNMATCHED_CLIENT_BUDGET = 10.0e-6  # a frame and a request object are read before the same comparison: 5.2 us measured

CHILD = (
    """
import json, sys, time
from types import ModuleType
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import build_lane

EVENTS, ROUNDS, MATCHED = @EVENTS@, @ROUNDS@, @MATCHED@
journal = RuntimeJournal(max_events=EVENTS * ROUNDS, max_bytes=1 << 30)
lane = build_lane(("security-sinks",), journal, str, audit=AuditHub(), request_values=True, context_id="ctx",
                  owner=lambda scope: "app:handler")
lane.attach()
MODULE = b"import os\\n" * 2_000
TEXTS = [b"alice-smith + %d" % position for position in range(MATCHED)]
serial = iter(range(1_000_000))

def request(query):
    scope = {"query_string": query, "path_params": {}}
    return RequestInfo(f"{next(serial):016x}", "ctx", "GET", "/", None, 0, None, scope=scope)

def events(current, sources, filename, count):
    audit, size = sys.audit, len(sources)
    token = REQUEST.set(current)
    try:
        start = time.perf_counter()
        for position in range(count):
            audit("compile", sources[position % size], filename)
        return (time.perf_counter() - start) / count
    finally:
        REQUEST.reset(token)

JINJA = ModuleType("jinja2.environment")
exec("class Environment:\\n def from_string(self, source): pass\\n def compile_expression(self, source): pass",
     JINJA.__dict__)
sys.modules["jinja2.environment"] = JINJA
from_string = JINJA.Environment().from_string

def templates(current, sources, count):
    size = len(sources)
    token = REQUEST.set(current)
    try:
        start = time.perf_counter()
        for position in range(count):
            from_string(sources[position % size])
        return (time.perf_counter() - start) / count
    finally:
        REQUEST.reset(token)

def rounds(run):
    sides = {False: [], True: []}
    for i in range(ROUNDS):
        for on in ((False, True) if i % 2 == 0 else (True, False)):
            lane.switch("security-sinks", on)
            sides[on].append(run())
    lane.switch("security-sinks", False)
    return sides[False], sides[True]

MANY = "&".join(f"q{i}=value-{i:03d}" for i in range(32)).encode()
outside = rounds(lambda: events(None, [MODULE], "/srv/app/module.py", EVENTS))
ignored = rounds(lambda: events(request(MANY), [MODULE], "/srv/app/module.py", EVENTS))
unmatched = rounds(lambda: events(request(MANY), [b"1 + 1111"], "<string>", EVENTS))
nothing = len(lane.rows.drain("security-sinks"))
matched = rounds(lambda: events(request(b"q=alice-smith"), TEXTS, "<string>", MATCHED))
events_recorded = len(lane.rows.drain("security-sinks"))
template_outside = rounds(lambda: templates(None, ["Hi {{ name }}"], EVENTS))
template_unmatched = rounds(lambda: templates(request(MANY), ["Hi {{ name }}"], EVENTS))
template_nothing = len(lane.rows.drain("security-sinks"))
SOURCES = [text.decode() for text in TEXTS]
template_matched = rounds(lambda: templates(request(b"q=alice-smith"), SOURCES, MATCHED))
template_recorded = len(lane.rows.drain("security-sinks"))

# the library's own request and URL, sent by functions that do nothing else; the caller holds the URL's text
import httpx
HTTPX = ModuleType("httpx")
HTTPX.__name__ = "httpx._client"
exec("class Client:\\n def send(self, request): pass\\n def request(self, url, made): self.send(made)", HTTPX.__dict__)
HTTPX.Request, HTTPX.URL = httpx.Request, httpx.URL
sys.modules["httpx"] = HTTPX
YARL, REQREP, CONNECTOR, SESSION = map(
    ModuleType, ("yarl", "aiohttp.client_reqrep", "aiohttp.connector", "aiohttp.client"))
exec("class URL: __slots__ = ('_scheme', '_netloc', '_path', '_query')", YARL.__dict__)
exec("class ClientRequest: pass", REQREP.__dict__)
exec("class BaseConnector:\\n async def connect(self, req): pass", CONNECTOR.__dict__)
exec("async def request(str_or_url, connect, made): await connect(made)", SESSION.__dict__)
sys.modules.update({module.__name__: module for module in (YARL, REQREP, CONNECTOR)})

def aio_request(text):
    url, made = YARL.URL(), REQREP.ClientRequest()
    url._scheme, url._netloc, url._path, url._query = "http", "up.test", "/" + text, "k=v"
    made.url = url
    return made

connect = CONNECTOR.BaseConnector().connect

def aio_send(url, made):
    try:
        SESSION.request(url, connect, made).send(None)
    except StopIteration:
        pass

def sends(send, current, requests, count):
    size = len(requests)
    token = REQUEST.set(current)
    try:
        start = time.perf_counter()
        for position in range(count):
            send(*requests[position % size])
        return (time.perf_counter() - start) / count
    finally:
        REQUEST.reset(token)

clients = {}
for name, send, make in (
    ("httpx", HTTPX.Client().request, lambda text: httpx.Request("GET", f"http://up.test/{text}?k=v")),
    ("aiohttp", aio_send, aio_request),
):
    same, distinct = ([(f"http://up.test/{text}?k=v", make(text)) for text in texts]
                      for texts in (["other"], [f"alice-smith/{position}" for position in range(MATCHED)]))
    timed = {"outside": rounds(lambda: sends(send, None, same, EVENTS)),
             "unmatched": rounds(lambda: sends(send, request(MANY), same, EVENTS)),
             "text": rounds(lambda: sends(send, request(MANY.replace(b"=value", b"=Value")), same, EVENTS))}
    timed["nothing"] = len(lane.rows.drain("security-sinks"))
    timed["matched"] = rounds(lambda: sends(send, request(b"q=alice-smith"), distinct, MATCHED))
    timed["recorded"] = len(lane.rows.drain("security-sinks"))
    clients[name] = timed
print(json.dumps({"clients": clients, "template_outside": template_outside, "template_unmatched": template_unmatched,
                  "template_matched": template_matched, "template_nothing": template_nothing,
                  "template_recorded": template_recorded,
                  "outside": outside, "ignored": ignored, "unmatched": unmatched, "matched": matched,
                  "nothing": nothing, "recorded": events_recorded}))
""".replace("@EVENTS@", str(EVENTS))
    .replace("@ROUNDS@", str(ROUNDS))
    .replace("@MATCHED@", str(MATCHED))
)


@pytest.fixture(scope="module")
def measured() -> dict[str, Any]:
    skip_under_coverage()
    done = subprocess.run([sys.executable, "-I", "-c", CHILD], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("case", ["outside", "ignored"])
def test_compile_event_overhead(measured: dict[str, Any], case: str) -> None:
    check_budget(f"compile event ({case})", Paired(*measured[case]), IGNORED_EVENT_BUDGET, "us/event", 1e-6)


def test_unmatched_compile_event_overhead(measured: dict[str, Any]) -> None:
    assert measured["nothing"] == 0
    check_budget("compile event, no match", Paired(*measured["unmatched"]), UNMATCHED_EVENT_BUDGET, "us/event", 1e-6)


def test_matched_compile_event_overhead(measured: dict[str, Any]) -> None:
    assert measured["recorded"] == ROUNDS * MATCHED
    check_budget("compile event, one row", Paired(*measured["matched"]), MATCHED_EVENT_BUDGET, "us/event", 1e-6)


def test_template_outside_a_request_overhead(measured: dict[str, Any]) -> None:
    case = Paired(*measured["template_outside"])
    check_budget("template source, no request", case, IGNORED_EVENT_BUDGET, "us/call", 1e-6)


def test_unmatched_template_overhead(measured: dict[str, Any]) -> None:
    assert measured["template_nothing"] == 0
    case = Paired(*measured["template_unmatched"])
    check_budget("template source, no match", case, UNMATCHED_EVENT_BUDGET, "us/call", 1e-6)


def test_matched_template_overhead(measured: dict[str, Any]) -> None:
    assert measured["template_recorded"] == ROUNDS * MATCHED
    check_budget(
        "template source, one row", Paired(*measured["template_matched"]), MATCHED_EVENT_BUDGET, "us/call", 1e-6
    )


@pytest.mark.parametrize("client", ["httpx", "aiohttp"])
def test_client_url_outside_a_request_overhead(measured: dict[str, Any], client: str) -> None:
    case = Paired(*measured["clients"][client]["outside"])
    check_budget(f"{client} URL, no request", case, IGNORED_EVENT_BUDGET, "us/call", 1e-6)


@pytest.mark.parametrize("client", ["httpx", "aiohttp"])
@pytest.mark.parametrize("case", ["unmatched", "text"])  # "text": values a client may rewrite, so what it was given too
def test_unmatched_client_url_overhead(measured: dict[str, Any], client: str, case: str) -> None:
    assert measured["clients"][client]["nothing"] == 0
    timed = Paired(*measured["clients"][client][case])
    check_budget(f"{client} URL, no match ({case})", timed, UNMATCHED_CLIENT_BUDGET, "us/call", 1e-6)


@pytest.mark.parametrize("client", ["httpx", "aiohttp"])
def test_matched_client_url_overhead(measured: dict[str, Any], client: str) -> None:
    assert measured["clients"][client]["recorded"] == ROUNDS * MATCHED
    case = Paired(*measured["clients"][client]["matched"])
    check_budget(f"{client} URL, one row", case, MATCHED_EVENT_BUDGET, "us/call", 1e-6)
