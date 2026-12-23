"""L3.10 Part B budgets (B10): what the security-sinks sensor adds per outbound-URL audit event.

Subscribed-event cases: REQUEST unset, a body chunk, one value, and 32 non-matching values over more than
32 distinct URLs. Each case stays within the processes-sensor budget (6.0 us/event), except the two 32-value rows
(7.5 us/event) and the long-URL row, which is bounded relative to the bare search it cannot avoid.
See docs/development/overhead-budgets.md ("Moved budgets").
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from typing import Any

from tests.overhead import check_budget, paired

EVENTS = 2_000
ROUNDS = 15
MATCHED_EVENTS = 20
MATCHED_ROUNDS = 40
LONG_EVENTS = 20
LONG_ROUNDS = 30
URL_SENSOR_BUDGET = 6.0e-6  # at most the processes-sensor budget (6 us/event)
# the two 32-value rows: about 10 % over the worst Windows runner run (6.80 us); see "Moved budgets"
URL_32_VALUES_BUDGET = 7.5e-6
# Measured base 2026-12-06 (5 runs, -n 0, ~21.5% CPU): 64.565 us/event median
# (57.495 to 67.745, noise 1.920 us), ~1.9x margin -> 120 us/event.
MATCHED_URL_BUDGET = 120.0e-6
# The long-URL row is dominated by the 32-value search over the 8 KiB cut, whose cost depends on the interpreter
# build (about 2.5x slower on uv standalone CPython than on a distro build): it is bounded relative to that bare
# search, timed in the same process, instead of an absolute number. See "Moved budgets".
LONG_URL_FACTOR = 1.40

CHILD = (
    """
import json, random, string, sys, time
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.processes import ProcessesSensor
from sharpit.engine.sensors.rows import SensorRows, TeeSink
from sharpit.engine.sensors.sinks import SecuritySinksSensor, SinkMatcher
from sharpit.engine.sensors.sinks.url import MAX_FIRST_LINE
from sharpit.engine.sensors.sinks.values import _scan

EVENTS, ROUNDS = @EVENTS@, @ROUNDS@
MATCHED_EVENTS, MATCHED_ROUNDS = @MATCHED_EVENTS@, @MATCHED_ROUNDS@
LONG_EVENTS = @LONG_EVENTS@
LONG_ROUNDS = @LONG_ROUNDS@
journal = RuntimeJournal(sources=["processes", "security-sinks"], max_events=EVENTS * ROUNDS * 3)
sink = TeeSink(journal, SensorRows())
matcher = SinkMatcher("ctx", True, owner=lambda _scope: "app:fn")
sensor = SecuritySinksSensor(matcher)
dummy = ProcessesSensor(context_id="ctx")
hub = AuditHub()
hub.enable(dummy, sink)  # installs the real hook once; both sides pay the resident dispatcher alike
hub.disable(dummy)

class FakeConn:
    def __init__(self, host, port):
        self.host = host
        self.port = port

conn = FakeConn("api.example.com", 443)
FIRST_SENDS = [
    f"GET /items/item-{i}/view?q=other HTTP/1.1\\r\\nHost: api.example.com\\r\\n\\r\\n".encode()
    for i in range(64)
]
URLS = [f"https://api.example.com/items/item-{i}/view?q=other" for i in range(64)]
BODY_CHUNK = b"x" * 4096
MATCHED_SENDS = [
    f"GET /items/{i}/alice-smith/42?token=secret&q=alice-smith HTTP/1.1\\r\\nHost: api.example.com\\r\\n\\r\\n".encode()
    for i in range(MATCHED_EVENTS)
]
_long_pad = "ab12cd34ef" * 100_000
LONG_URLS = [f"https://api.example.com/items/item-{i}/view?pad={_long_pad}" for i in range(LONG_EVENTS)]

def requests_for(query):
    scope = {"query_string": query, "path_params": {}}
    return [RequestInfo(f"{r:016x}", "ctx", "GET", "/", None, 0, None, scope=scope) for r in range(10)]

_rnd = random.Random(3)
_no_prefix_vals = ["".join(_rnd.choice(string.ascii_lowercase) for _ in range(10)) for _ in range(32)]
requests_one = requests_for(b"q=unmatchedval")
requests_prefixed = requests_for("&".join(f"q{i}=unmatched{i:03d}" for i in range(32)).encode())
requests_many = requests_for("&".join(f"q{i}={v}" for i, v in enumerate(_no_prefix_vals)).encode())

def send_no_req():
    audit, sends = sys.audit, FIRST_SENDS
    start = time.perf_counter()
    for i in range(EVENTS):
        audit("http.client.send", conn, sends[i & 63])
    return (time.perf_counter() - start) / EVENTS

def send_body_chunk():
    audit, chunk = sys.audit, BODY_CHUNK
    start = time.perf_counter()
    for req in requests_many:
        token = REQUEST.set(req)
        try:
            for _ in range(200):
                audit("http.client.send", conn, chunk)
        finally:
            REQUEST.reset(token)
    return (time.perf_counter() - start) / EVENTS

def send_with(requests):
    def run():
        audit, sends = sys.audit, FIRST_SENDS
        i = 0
        start = time.perf_counter()
        for req in requests:
            token = REQUEST.set(req)
            try:
                for _ in range(200):
                    audit("http.client.send", conn, sends[i & 63])
                    i += 1
            finally:
                REQUEST.reset(token)
        return (time.perf_counter() - start) / EVENTS
    return run

def urllib_with(requests):
    def run():
        audit, urls = sys.audit, URLS
        i = 0
        start = time.perf_counter()
        for req in requests:
            token = REQUEST.set(req)
            try:
                for _ in range(200):
                    audit("urllib.Request", urls[i & 63], None, {}, "GET")
                    i += 1
            finally:
                REQUEST.reset(token)
        return (time.perf_counter() - start) / EVENTS
    return run

def measure_rounds(round_, before_on=None):
    off, on = [], []
    for i in range(ROUNDS):
        for side in (("off", "on") if i % 2 == 0 else ("on", "off")):
            if side == "on":
                if before_on is not None:
                    before_on()
                hub.enable(sensor, sink)
            out = round_()
            hub.disable(sensor)
            (on if side == "on" else off).append(out)
    return off, on

no_req_off, no_req_on = measure_rounds(send_no_req)
chunk_off, chunk_on = measure_rounds(send_body_chunk, matcher.clear)
checks_before_matched = matcher.holder_status()["checks"]
one_off, one_on = measure_rounds(send_with(requests_one), matcher.clear)
prefixed_off, prefixed_on = measure_rounds(send_with(requests_prefixed), matcher.clear)
many_off, many_on = measure_rounds(send_with(requests_many), matcher.clear)
urllib_off, urllib_on = measure_rounds(urllib_with(requests_many), matcher.clear)
long_checks_delta = 0
long_scope = {"query_string": "&".join(f"q{i}={v}" for i, v in enumerate(_no_prefix_vals)).encode(), "path_params": {}}
long_off, long_on, long_bare = [], [], []
for r in range(LONG_ROUNDS):
    for side in (("off", "on") if r % 2 == 0 else ("on", "off")):
        reqs = [
            RequestInfo(f"l{r:04x}{k:011x}", "ctx", "GET", "/", None, 0, None, scope=long_scope)
            for k in range(LONG_EVENTS)
        ]
        if side == "on":
            sensor.wipe()
            for k, rq in enumerate(reqs):
                matcher.match_trusted(rq, f"warm-{k}", "url")
            hub.enable(sensor, sink)
        before_round_checks = matcher.holder_status()["checks"]
        audit = sys.audit
        start = time.perf_counter()
        for k, rq in enumerate(reqs):
            token = REQUEST.set(rq)
            try:
                audit("urllib.Request", LONG_URLS[k], None, {}, "GET")
            finally:
                REQUEST.reset(token)
        dt = (time.perf_counter() - start) / LONG_EVENTS
        hub.disable(sensor)
        if side == "on":
            long_checks_delta += matcher.holder_status()["checks"] - before_round_checks
        (long_on if side == "on" else long_off).append(dt)
    # the bare search the sensor cannot avoid (the production _scan over the cut), timed in the same round as the pair
    # it bounds; it stays out of measure_rounds because it must share each round with that pair
    start = time.perf_counter()
    for url in LONG_URLS:
        _scan(url[:MAX_FIRST_LINE], _no_prefix_vals)
    long_bare.append((time.perf_counter() - start) / LONG_EVENTS)
long_stopped = matcher.holder_status()["stopped"]

matched_scope = {"query_string": b"q=alice-smith", "path_params": {}}
matched_off, matched_on = [], []
for r in range(MATCHED_ROUNDS):
    for side in (("off", "on") if r % 2 == 0 else ("on", "off")):
        sensor.wipe()
        req = RequestInfo(f"m{r:015x}", "ctx", "GET", "/", None, 0, None, scope=matched_scope)
        if side == "on":
            matcher.match_trusted(req, "warm-entry-miss", "url")
            hub.enable(sensor, sink)
        token = REQUEST.set(req)
        try:
            audit = sys.audit
            start = time.perf_counter()
            for s in MATCHED_SENDS:
                audit("http.client.send", conn, s)
            dt = (time.perf_counter() - start) / MATCHED_EVENTS
        finally:
            REQUEST.reset(token)
            hub.disable(sensor)
        (matched_on if side == "on" else matched_off).append(dt)

status = matcher.holder_status()
print(json.dumps({
    "events": list(sensor.events),
    "checks_delta": status["checks"] - checks_before_matched,
    "long_checks_delta": long_checks_delta,
    "long_stopped": long_stopped,
    "stopped": status["stopped"],
    "recorded": journal.status()["recorded"],
    "no_req_off": no_req_off, "no_req_on": no_req_on,
    "chunk_off": chunk_off, "chunk_on": chunk_on,
    "one_off": one_off, "one_on": one_on,
    "prefixed_off": prefixed_off, "prefixed_on": prefixed_on,
    "many_off": many_off, "many_on": many_on,
    "urllib_off": urllib_off, "urllib_on": urllib_on,
    "long_off": long_off, "long_on": long_on, "long_bare": long_bare,
    "matched_off": matched_off, "matched_on": matched_on,
}))
""".replace("@EVENTS@", str(EVENTS))
    .replace("@ROUNDS@", str(ROUNDS))
    .replace("@MATCHED_EVENTS@", str(MATCHED_EVENTS))
    .replace("@MATCHED_ROUNDS@", str(MATCHED_ROUNDS))
    .replace("@LONG_EVENTS@", str(LONG_EVENTS))
    .replace("@LONG_ROUNDS@", str(LONG_ROUNDS))
)


def _measure() -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(CHILD)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _result(off: list[float], on: list[float], rounds: int = ROUNDS) -> Any:
    rounds_off, rounds_on = iter(off), iter(on)
    return paired(lambda: next(rounds_off), lambda: next(rounds_on), rounds)


def test_url_sink_subscribed_event_overhead_within_budget() -> None:
    measured = _measure()
    assert tuple(measured["events"]) == ("urllib.Request", "http.client.send", "compile")
    assert measured["checks_delta"] > 0
    assert measured["long_checks_delta"] == LONG_ROUNDS * LONG_EVENTS
    assert measured["long_stopped"] == 0
    assert measured["stopped"] == 0
    assert measured["recorded"] == {"security-sinks": MATCHED_ROUNDS * MATCHED_EVENTS}
    check_budget(
        "security-sinks url (no request)",
        _result(measured["no_req_off"], measured["no_req_on"]),
        URL_SENSOR_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks url (body chunk)",
        _result(measured["chunk_off"], measured["chunk_on"]),
        URL_SENSOR_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks url (matcher on, 1 value)",
        _result(measured["one_off"], measured["one_on"]),
        URL_SENSOR_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks url (matcher on, 32 prefixed values)",
        _result(measured["prefixed_off"], measured["prefixed_on"]),
        URL_SENSOR_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks url (matcher on, 32 values)",
        _result(measured["many_off"], measured["many_on"]),
        URL_32_VALUES_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks urllib.Request (matcher on, 32 values)",
        _result(measured["urllib_off"], measured["urllib_on"]),
        URL_32_VALUES_BUDGET,
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks urllib.Request (1 MB URL cut to 8 KiB, 32 values)",
        _result(measured["long_off"], measured["long_on"], LONG_ROUNDS),
        # min, like the paired overhead (min on - min off): a busy round must not loosen the budget
        LONG_URL_FACTOR * min(measured["long_bare"]),
        "us/event",
        1e-6,
    )
    check_budget(
        "security-sinks url (matched path, row built)",
        _result(measured["matched_off"], measured["matched_on"], MATCHED_ROUNDS),
        MATCHED_URL_BUDGET,
        "us/event",
        1e-6,
    )
