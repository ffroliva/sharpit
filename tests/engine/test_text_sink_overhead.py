"""Budgets of the text sinks: what the security-sinks sensor adds to a ``compile`` audit event or a template source.

Every import raises the event, so an ignored one is timed with 32 request values held and outside a request. One child
interpreter times the sensor on against off, alternating round by round. See docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
from tests.overhead import Paired, check_budget

EVENTS = 2_000
ROUNDS = 15
MATCHED = 20
IGNORED_EVENT_BUDGET = 6.0e-6  # at most the processes-sensor budget, as for an ignored URL event
UNMATCHED_EVENT_BUDGET = 7.5e-6  # as an outbound URL compared with 32 values: the same comparison
MATCHED_EVENT_BUDGET = 120.0e-6  # as a matched outbound URL: one row, handed over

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
print(json.dumps({"template_outside": template_outside, "template_unmatched": template_unmatched,
                  "template_matched": template_matched, "template_nothing": template_nothing,
                  "template_recorded": len(lane.rows.drain("security-sinks")),
                  "outside": outside, "ignored": ignored, "unmatched": unmatched, "matched": matched,
                  "nothing": nothing, "recorded": events_recorded}))
""".replace("@EVENTS@", str(EVENTS))
    .replace("@ROUNDS@", str(ROUNDS))
    .replace("@MATCHED@", str(MATCHED))
)


@pytest.fixture(scope="module")
def measured() -> dict[str, Any]:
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
