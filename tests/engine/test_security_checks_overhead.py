"""Budgets of the security checks: what a watched call, a recorded one and an idle request start add.

One child interpreter times the sensor on against off, the two alternating round by round, through ``build_lane`` with
one group on a function of its own. See docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
from tests.overhead import Paired, check_budget

CALLS = 2_000
ROUNDS = 15
WATCHED_CALL_BUDGET = 4.0e-6  # a watched call whose argument is nothing to report
RECORDED_CALL_BUDGET = 40.0e-6  # a reported call: attribution, one row in the ring and in the journal
REQUEST_START_BUDGET = 1.0e-6  # a host request while one group waits, or while six coroutines are watched

CHILD = """
import json, sys, time, types
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.lane import build_lane
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.watch import Argument, Watch

CALLS, ROUNDS = @CALLS@, @ROUNDS@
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
print(json.dumps({"strong": strong, "weak": weak, "idle": idle, "watching": watching,
                  "nothing": nothing, "recorded": len(recorded), "dropped": watched.rows.dropped("security-sinks")}))
""".replace("@CALLS@", str(CALLS)).replace("@ROUNDS@", str(ROUNDS))


@pytest.fixture(scope="module")
def measured() -> dict[str, Any]:
    done = subprocess.run([sys.executable, "-I", "-c", CHILD], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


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
