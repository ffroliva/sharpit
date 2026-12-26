"""Budgets of the security checks: what a watched call, a recorded one, a request start and a request end add.

One child interpreter times the sensor on against off, the two alternating round by round, through ``build_lane`` with
one group on a function of its own. A second one times the groups sharpit ships, each on the function it watches. See
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
from tests.overhead import Paired, check_budget, skip_under_coverage

CALLS = 2_000
ROUNDS = 15
WATCHED_CALL_BUDGET = 4.0e-6  # a watched call whose argument is nothing to report
BUILT_IN_CALL_BUDGET = 6.0e-6  # as for the other sinks: a call of a function sharpit watches, nothing to report
RECORDED_CALL_BUDGET = 40.0e-6  # a reported call: attribution and one row in the queue, not its later move
REQUEST_START_BUDGET = 1.0e-6  # a host request while one group waits, or while six coroutines are watched
REQUEST_END_BUDGET = 1.0e-6  # a request end with nothing to move
FEW = 5
FEW_ROWS_BUDGET = 100.0e-6  # a request end that moves FEW rows to the ring and the journal

CHILD = (
    """
import json, sys, time, types
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.lane import build_lane
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.watch import Argument, Watch

CALLS, ROUNDS, FEW = @CALLS@, @ROUNDS@, @FEW@
BUILT_IN = checks.CHECK_GROUPS
crypto = types.ModuleType("budget_crypto")
exec("def digest(name): return name", crypto.__dict__)
for position in range(6):
    exec(f"async def send{position}(name): return name", crypto.__dict__)
sys.modules["budget_crypto"] = crypto

def reader(name):
    return name if name == "MD5" else None

def group(module):
    return checks.GroupSpec(module, module, checks.WEAK_DIGEST, (Watch(module, "digest", reader, (Argument("name"),)),))

def lane_for(*groups):
    checks.CHECK_GROUPS = groups
    journal = RuntimeJournal(max_events=CALLS * ROUNDS * 2, max_bytes=1 << 30)
    lane = build_lane(("security-sinks",), journal, str, context_id="ctx")
    lane.attach()
    return lane

def calls(name):
    digest = crypto.digest
    start = time.perf_counter()
    for _ in range(CALLS):
        digest(name)
    return (time.perf_counter() - start) / CALLS

def starts(lane):
    start = time.perf_counter()
    for _ in range(CALLS):
        lane.request_started()
    return (time.perf_counter() - start) / CALLS

def ends(lane, rows, count):
    spent = 0.0
    for _ in range(count):
        for _ in range(rows):
            crypto.digest("MD5")
        start = time.perf_counter()
        lane.request_ended("r1")
        spent += time.perf_counter() - start
    return spent / count

def rounds(lane, run):
    sides = {False: [], True: []}
    for i in range(ROUNDS):
        for on in ((False, True) if i % 2 == 0 else (True, False)):
            lane.switch("security-sinks", on)
            sides[on].append(run())
    lane.switch("security-sinks", False)
    return sides[False], sides[True]

watched = lane_for(group("budget_crypto"))
strong = rounds(watched, lambda: calls("SHA-256"))
nothing = len(watched.rows.drain("security-sinks"))
weak = rounds(watched, lambda: calls("MD5"))
recorded = watched.rows.drain("security-sinks")
waiting = lane_for(group("budget_absent"))
idle = rounds(waiting, lambda: starts(waiting))
sends = tuple(Watch("budget_crypto", f"send{position}", reader, (Argument("name"),)) for position in range(6))
coroutines = lane_for(checks.GroupSpec("sends", "sends", checks.WEAK_DIGEST, sends))
watching = rounds(coroutines, lambda: starts(coroutines))
ending = lane_for(group("budget_crypto"))
empty = rounds(ending, lambda: ends(ending, 0, CALLS))
few = rounds(ending, lambda: ends(ending, FEW, CALLS // 10))
print(json.dumps({"empty": empty, "few": few, "strong": strong, "weak": weak, "idle": idle, "watching": watching,
                  "nothing": nothing, "recorded": len(recorded), "dropped": watched.rows.dropped("security-sinks")}))
""".replace("@CALLS@", str(CALLS))
    .replace("@ROUNDS@", str(ROUNDS))
    .replace("@FEW@", str(FEW))
)

# one watched function for each path: a call with nothing to report, and one that gives a row
BUILT_IN_CHILD = (
    CHILD[: CHILD.index("watched = lane_for")]
    + """
def timed(call):
    start = time.perf_counter()
    for _ in range(CALLS):
        call()
    return (time.perf_counter() - start) / CALLS

result = {}
built_in = lane_for(*BUILT_IN)  # before any library is imported
result["waiting"] = rounds(built_in, lambda: starts(built_in))
import importlib.util
spec = importlib.util.find_spec("colorsys")
loader = importlib.util.LazyLoader(spec.loader)
lazy = sys.modules["Crypto.Cipher.AES"] = importlib.util.module_from_spec(spec)
loader.exec_module(lazy)
result["lazy"] = rounds(built_in, lambda: starts(built_in))
assert type(lazy) is not types.ModuleType, "the lazy module was loaded"
import hashlib, xml.sax, xml.sax.expatreader
base, aes = types.ModuleType("cryptography.hazmat.primitives.ciphers.base"), types.ModuleType("Crypto.Cipher.AES")
exec("class Cipher:\\n    def __init__(self, algorithm, mode, backend=None): pass", base.__dict__)
exec("def new(key, mode, *args, **kwargs): pass", aes.__dict__)
sys.modules.update({base.__name__: base, aes.__name__: aes})
AES, GCM, ECB = (type(name, (), {})() for name in ("AES", "GCM", "ECB"))
parser, features = xml.sax.make_parser(), xml.sax.handler
paths = {
    "Cipher": (lambda: base.Cipher(AES, GCM), lambda: base.Cipher(AES, ECB)),
    "AES.new": (lambda: aes.new(b"", 2), lambda: aes.new(b"", 1)),
    "hashlib.new": (lambda: hashlib.new("sha256", b"tea"), lambda: hashlib.new("md5", b"tea")),
    "setFeature": (lambda: parser.setFeature(features.feature_namespaces, False),
                   lambda: parser.setFeature(features.feature_external_ges, True)),
}
for name, (nothing, row) in paths.items():
    result[name] = rounds(built_in, lambda: timed(nothing))
    assert not built_in.rows.drain("security-sinks")
    dropped = built_in.rows.dropped("security-sinks")
    result[name + ", one row"] = rounds(built_in, lambda: timed(row))
    seen = len(built_in.rows.drain("security-sinks")) + built_in.rows.dropped("security-sinks") - dropped
    assert seen == CALLS * ROUNDS, (name, seen)
print(json.dumps(result))
"""
)
BUILT_IN_PATHS = ("hashlib.new", "setFeature", "Cipher", "AES.new")


def _run(child: str) -> dict[str, Any]:
    done = subprocess.run([sys.executable, "-I", "-c", child], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def built_in() -> dict[str, Any]:
    skip_under_coverage()
    return _run(BUILT_IN_CHILD)


@pytest.fixture(scope="module")
def measured() -> dict[str, Any]:
    skip_under_coverage()
    return _run(CHILD)


def test_watch_callback_overhead(measured: dict[str, Any]) -> None:
    assert measured["nothing"] == 0
    check_budget("watched call, nothing to report", Paired(*measured["strong"]), WATCHED_CALL_BUDGET, "us/call", 1e-6)


def test_recorded_check_overhead(measured: dict[str, Any]) -> None:
    assert measured["recorded"] + measured["dropped"] == CALLS * ROUNDS
    check_budget("watched call, one row", Paired(*measured["weak"]), RECORDED_CALL_BUDGET, "us/call", 1e-6)


def test_request_start_overhead_while_a_group_waits(measured: dict[str, Any]) -> None:
    check_budget("request start, one group waiting", Paired(*measured["idle"]), REQUEST_START_BUDGET, "us/start", 1e-6)


def test_request_start_overhead_while_six_coroutines_are_watched(measured: dict[str, Any]) -> None:
    result = Paired(*measured["watching"])
    check_budget("request start, six coroutines watched", result, REQUEST_START_BUDGET, "us/start", 1e-6)


def test_request_end_overhead_with_nothing_to_move(measured: dict[str, Any]) -> None:
    check_budget("request end, no rows", Paired(*measured["empty"]), REQUEST_END_BUDGET, "us/end", 1e-6)


def test_request_end_overhead_with_a_few_rows(measured: dict[str, Any]) -> None:
    check_budget("request end, five rows", Paired(*measured["few"]), FEW_ROWS_BUDGET, "us/end", 1e-6)


@pytest.mark.parametrize("path", BUILT_IN_PATHS)
def test_built_in_check_overhead_with_nothing_to_report(built_in: dict[str, Any], path: str) -> None:
    check_budget(f"{path}, nothing to report", Paired(*built_in[path]), BUILT_IN_CALL_BUDGET, "us/call", 1e-6)


@pytest.mark.parametrize("path", BUILT_IN_PATHS)
def test_built_in_check_overhead_of_a_row(built_in: dict[str, Any], path: str) -> None:
    check_budget(f"{path}, one row", Paired(*built_in[f"{path}, one row"]), RECORDED_CALL_BUDGET, "us/call", 1e-6)


def test_request_start_overhead_while_the_built_in_groups_wait(built_in: dict[str, Any]) -> None:
    waiting = Paired(*built_in["waiting"])
    check_budget("request start, built-in groups waiting", waiting, REQUEST_START_BUDGET, "us/start", 1e-6)


def test_request_start_overhead_while_a_module_waits_to_be_loaded_lazily(built_in: dict[str, Any]) -> None:
    waiting = Paired(*built_in["lazy"])
    check_budget("request start, one module not loaded yet", waiting, REQUEST_START_BUDGET, "us/start", 1e-6)
