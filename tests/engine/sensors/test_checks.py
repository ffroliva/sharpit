"""The security checks: rows of watched calls, attributed, switched per group and apart from request-value matching.

No library is watched in production yet: every group here watches a function defined in the test.
"""

from __future__ import annotations

import _thread
import functools
import os
import sys
import threading
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import pytest
from tests.engine.sensors.own_code import as_own

from sharpit.engine.capture import frames
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors import rows
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import SensorLane, build_lane
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.checks import WEAK_CIPHER, WEAK_DIGEST, GroupSpec
from sharpit.engine.sensors.sinks.watch import Argument, Watch

CRYPTO = "sharpit_test_crypto"
STDLIB = os.path.dirname(os.__file__)
PACKAGES = os.path.join(STDLIB, "site-packages")
CALLER = """
import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.pool import ThreadPool

import anyio

def digest(crypto, name="MD5"):
    return crypto.digest(name)

def through(library, crypto, name="MD5"):
    return library.digest(crypto, name)

def dispatched(crypto):
    return functools.singledispatch(crypto.digest)("MD5")

def pooled(crypto):
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(crypto.digest, "MD5").result()

def mapped(crypto):
    with ThreadPool(1) as pool:
        return pool.map(crypto.digest, ["MD5"])

async def fetch(crypto):
    return await crypto.send("MD5")

async def looped(how, crypto, library):
    loop = asyncio.get_running_loop()
    if how == "gather":
        await asyncio.gather(crypto.send("MD5"))
    elif how == "create_task":
        await asyncio.create_task(crypto.send("MD5"))
    elif how == "call_soon":
        loop.call_soon(crypto.digest, "MD5")
        await asyncio.sleep(0)
    elif how == "to_thread":
        await asyncio.to_thread(crypto.digest, "MD5")
    elif how == "library":
        await asyncio.gather(library.fetch(crypto))
    elif how == "anyio_thread":
        await anyio.to_thread.run_sync(crypto.digest, "MD5")
    elif how == "anyio_group":
        async with anyio.create_task_group() as group:
            group.start_soon(crypto.send, "MD5")
    elif how == "anyio_library":
        async with anyio.create_task_group() as group:
            group.start_soon(library.fetch, crypto)
    elif how == "wait_for":
        await asyncio.wait_for(crypto.send("MD5"), 5)
    elif how == "eager":
        loop.set_task_factory(asyncio.eager_task_factory)
        await asyncio.create_task(crypto.send("MD5"))

def run(how, crypto, library):
    asyncio.run(looped(how, crypto, library))
"""


def _module(name: str, filename: str, source: str) -> ModuleType:
    module = ModuleType(name)
    exec(compile(source, filename, "exec"), module.__dict__)
    return module


NAME = (Argument("name"),)


@as_own
def _weak(name: str) -> str | None:
    if name == "broken":
        raise ValueError(f"cannot read {name}")
    if name == "deep":
        raise RecursionError
    return name if name.startswith(("MD5", "DES")) else None


DIGESTS = GroupSpec("weak-digests", "weak digests", WEAK_DIGEST, (Watch(CRYPTO, "digest", _weak, NAME),))
SENDS = GroupSpec("sends", "sends", WEAK_DIGEST, (Watch(CRYPTO, "send", _weak, NAME),))
CIPHERS = GroupSpec("weak-ciphers", "weak ciphers", WEAK_CIPHER, (Watch(CRYPTO, "cipher", _weak, NAME),))
RENAMED = GroupSpec(
    "weak-digests", "weak digests", WEAK_DIGEST, (Watch(CRYPTO, "digest", _weak, (Argument("algorithm"),)),)
)


@pytest.fixture
def crypto() -> Iterator[ModuleType]:
    source = "def digest(name):\n    return name\n\ndef cipher(name):\n    return name\n"
    source += "\nasync def send(name):\n    return name\n"
    module = _module(CRYPTO, os.path.join(PACKAGES, "crypto.py"), source)
    sys.modules[CRYPTO] = module
    yield module
    sys.modules.pop(CRYPTO, None)


@pytest.fixture
def shop() -> ModuleType:
    return _module("shop", os.path.join(os.getcwd(), "shop.py"), CALLER)


@pytest.fixture
def library() -> ModuleType:
    return _module("acme.digests", os.path.join(PACKAGES, "acme", "digests.py"), CALLER)


@pytest.fixture
def stdlib() -> ModuleType:
    return _module("pretend_uuid", os.path.join(STDLIB, "pretend_uuid.py"), CALLER)


class Lane:
    def __init__(self, lane: SensorLane, journal: RuntimeJournal, hooks: list[Any]) -> None:
        self.lane = lane
        self.journal = journal
        self.hooks = hooks

    def rows(self) -> list[dict[str, Any]]:
        return self.lane.rows.drain("security-sinks")

    def status(self, group: str = "weak-digests") -> checks.GroupStatus:
        return self.lane.check_groups()[group]


def _ids() -> list[str | None]:
    return [sys.monitoring.get_tool(i) for i in TOOL_IDS]


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Lane]]:
    if _ids() != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    made: list[Lane] = []

    def _build(
        *groups: GroupSpec, configured: tuple[str, ...] = ("security-sinks",), request_values: bool = False
    ) -> Lane:
        monkeypatch.setattr(checks, "CHECK_GROUPS", groups)
        journal, hooks = RuntimeJournal(), []
        audit = AuditHub(add_hook=hooks.append)
        lane = build_lane(
            configured, journal, lambda path: path, audit=audit, request_values=request_values, context_id="app"
        )
        assert lane is not None
        made.append(Lane(lane, journal, hooks))
        lane.attach()
        return made[-1]

    yield _build
    for lane in made:
        lane.lane.detach()
    assert _ids() == [None, None]


# ---- rows and attribution ----


def test_a_weak_algorithm_the_application_asks_for_is_a_row_and_a_strong_one_is_not(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto, "SHA-256")
    shop.digest(crypto, "MD5")
    [row] = lane.rows() or [{}]
    assert {key: row.get(key) for key in ("kind", "target", "origin", "callSite", "location")} == {
        "kind": "weak digest",
        "target": "MD5",
        "origin": "application",
        "callSite": "shop:digest",
        "location": None,
    }


# ported: SecuritySinksTests.aLibrarysRequestIsReportedApartWithTheApplicationFrameAboveIt
def test_a_librarys_request_is_reported_apart_with_the_application_frame_above_it(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, library: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.through(library, crypto)
    shop.through(library, crypto)
    found = [(row["origin"], row["location"], row["callSite"]) for row in lane.rows()]
    assert found == [("library", "acme.digests:digest", "shop:through")] * 2


# ported: SecuritySinksTests.anImmediateCallerInTheJdkIsTheJdksOwnUseAndIsNotAttributed
def test_an_immediate_caller_in_the_standard_library_is_counted_and_not_listed(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, stdlib: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.through(stdlib, crypto)
    before = lane.rows()
    shop.digest(crypto)
    assert before == []
    assert lane.status().runtime_calls == 1
    assert lane.status().errors == 0
    assert [row["callSite"] for row in lane.rows()] == ["shop:digest"]


# ported: SecuritySinksTests.anImmediateCallerInTheJdkIsTheJdksOwnUseAndIsNotAttributed
def test_a_call_made_through_functools_is_the_callers_own(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.dispatched(crypto)
    assert [(row["origin"], row["callSite"]) for row in lane.rows()] == [("application", "shop:dispatched")]
    assert lane.status().runtime_calls == 0


@pytest.mark.parametrize(
    ("how", "location"), [("pooled", "concurrent.futures.thread"), ("mapped", "multiprocessing.pool")]
)
def test_a_function_handed_to_a_thread_pool_is_still_listed(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, how: str, location: str
) -> None:
    lane = build(DIGESTS)
    getattr(shop, how)(crypto)
    found = [(row["origin"], row["callSite"], row["location"].split(":")[0]) for row in lane.rows()]
    assert found == [("unknown", None, location)]


@pytest.mark.parametrize(
    ("how", "origin", "call_site", "location"),
    [
        ("gather", "unknown", None, "asyncio.events:Handle._run"),
        ("create_task", "unknown", None, "asyncio.events:Handle._run"),
        ("call_soon", "unknown", None, "asyncio.events:Handle._run"),
        ("to_thread", "unknown", None, "concurrent.futures.thread:"),
        ("library", "library", None, "acme.digests:fetch"),
        ("anyio_thread", "unknown", None, "anyio._backends._asyncio:"),
        ("anyio_group", "unknown", None, "anyio."),
        ("anyio_library", "library", None, "acme.digests:fetch"),
        ("wait_for", "application", "shop:looped", None),
        ("eager", "application", "shop:looped", None),
    ],
)
def test_a_call_the_event_loop_makes_is_listed_and_never_blamed_on_who_runs_the_loop(
    build: Callable[..., Lane],
    crypto: ModuleType,
    shop: ModuleType,
    library: ModuleType,
    how: str,
    origin: str,
    call_site: str | None,
    location: str | None,
) -> None:
    lane = build(DIGESTS, SENDS)
    shop.run(how, crypto, library)
    [row] = lane.rows() or [{}]
    assert (row.get("origin"), row.get("callSite")) == (origin, call_site)
    assert str(row.get("location")).startswith(str(location))
    assert lane.status("sends").runtime_calls == 0


@pytest.mark.parametrize(
    ("filename", "runtime", "hands_over"),
    [
        (functools.__file__, True, True),
        (os.path.join(STDLIB, "asyncio", "tasks.py"), True, True),
        (os.path.join(STDLIB, "uuid.py"), True, False),
        ("<frozen importlib._bootstrap>", True, False),
        (frames.__file__, True, False),
        (os.path.join(PACKAGES, "functools.py"), False, False),
        (os.path.join(PACKAGES, "anyio", "to_thread.py"), False, True),
        (os.path.join(os.getcwd(), "anyio", "to_thread.py"), False, False),
        (os.path.join(os.getcwd(), "functools.py"), False, False),
        ("<string>", False, False),
    ],
    ids=[
        "functools",
        "asyncio",
        "standard-library",
        "frozen",
        "sharpit",
        "package",
        "anyio",
        "own-anyio",
        "application",
        "exec",
    ],
)
def test_which_files_are_pythons_own(filename: str, runtime: bool, hands_over: bool) -> None:
    assert (frames.is_runtime_frame(filename), frames.is_hand_over_frame(filename)) == (runtime, hands_over)


# ported: SecuritySinksTests.classNamesAndAlgorithmsAreShownSanitizedAndBounded
def test_names_and_algorithms_are_shown_sanitized_and_bounded(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto, "MD5\n<x>")
    shop.digest(crypto, "MD5" + "x" * 500)
    shop.__dict__["__name__"] = "shop\n" + "x" * 500
    shop.digest(crypto)
    shop.__dict__["__name__"] = object()
    shop.digest(crypto)
    rows = lane.rows()
    assert checks.algorithm_text("AES/ECB/PKCS5Padding") == "AES/ECB/PKCS5Padding"
    assert [row["target"] for row in rows] == ["MD5??x?", "MD5" + "x" * 61, "MD5", "MD5"]
    assert [row["callSite"] for row in rows[2:]] == ["shop?" + "x" * 195, "?:digest"]


@pytest.mark.parametrize(
    ("context_id", "request_id", "has_thread"), [("app", "r1", False), (None, None, True)], ids=["request", "thread"]
)
def test_a_row_names_its_request_or_its_thread(
    build: Callable[..., Lane],
    crypto: ModuleType,
    shop: ModuleType,
    context_id: str | None,
    request_id: str | None,
    has_thread: bool,
) -> None:
    lane = build(DIGESTS)
    token = REQUEST.set(None if context_id is None else RequestInfo("r1", context_id, "GET", "/", None, 0, None))
    try:
        shop.digest(crypto)
    finally:
        REQUEST.reset(token)
    assert [(row["requestId"], row["threadName"] is not None) for row in lane.rows()] == [(request_id, has_thread)]


def test_a_check_row_is_charged_and_ringed(build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto)
    ringed = lane.rows()
    kept = list(lane.journal.records("security-sinks"))
    assert len(ringed) == 1
    assert kept == ringed
    assert lane.journal._bytes > sum(len(str(value)) for key, value in ringed[0].items() if isinstance(value, str))


def test_a_watched_call_waits_for_no_lock_a_request_holds(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    with lane.journal._lock:
        worker = threading.Thread(target=shop.digest, args=(crypto,), daemon=True)
        worker.start()
        worker.join(5)
        stuck = worker.is_alive()
    worker.join(5)
    assert not stuck
    assert len(lane.rows()) == 1


def test_a_call_on_a_thread_python_did_not_start_registers_none(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane, done = build(DIGESTS), threading.Event()
    before = threading.active_count()

    def call() -> None:
        shop.digest(crypto)
        done.set()

    _thread.start_new_thread(call, ())
    ended = done.wait(5)
    assert ended
    assert threading.active_count() == before
    assert [row["threadName"] for row in lane.rows()] == ["unregistered"]


READS: dict[str, Callable[[Lane], int]] = {
    "ring": lambda lane: len(lane.rows()),
    "records": lambda lane: len(lane.journal.records("security-sinks")),
    "view": lambda lane: len(lane.journal.view(("security-sinks",))[1]["security-sinks"]),
    "feed": lambda lane: len(lane.journal.feed_window({"security-sinks"}, 10).events),
    "profile": lambda lane: len(lane.journal.request_profile_view("r1")[1].get("security-sinks", ())),
    "status": lambda lane: lane.journal.status()["recorded"].get("security-sinks", 0),
}


@pytest.mark.parametrize("read", READS)
def test_a_row_is_visible_at_once_to_every_reader(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, read: str
) -> None:
    lane = build(DIGESTS)
    lane.journal.offer({"source": "http", "requestId": "r1", "at": 1})
    token = REQUEST.set(RequestInfo("r1", "app", "GET", "/", None, 0, None))
    try:
        shop.digest(crypto)
        seen = READS[read](lane)
    finally:
        REQUEST.reset(token)
    assert seen == 1


def test_a_request_end_moves_its_rows_to_the_journal(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto)
    lane.lane.request_ended("r1")
    assert [event["source"] for event, *_ in lane.journal._events] == ["security-sinks"]


def test_a_request_end_moves_a_bounded_number_of_rows_and_the_rest_wait(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rows, "REQUEST_ROWS", 3)
    lane, moved = build(DIGESTS), []
    names = [f"MD5-{position}" for position in range(8)]
    for name in names:
        shop.digest(crypto, name)
    for _ in range(2):
        lane.lane.request_ended("r1")
        moved.append(len(lane.journal._events))
    assert moved == [3, 6]
    assert [row["target"] for row in lane.rows()] == names


def test_a_request_end_never_waits_for_a_reader(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto)
    assert lane.lane._checks is not None
    with lane.lane._checks._rows._publishing:
        worker = threading.Thread(target=lane.lane.request_ended, args=("r1",), daemon=True)
        worker.start()
        worker.join(2)
        stuck = worker.is_alive()
    worker.join(5)
    assert not stuck
    assert len(lane.rows()) == 1


def test_a_reader_that_waited_while_the_sensor_went_off_publishes_nothing_of_after(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto)
    assert lane.lane._checks is not None
    hand_over = lane.lane._checks._rows
    with hand_over._publishing:
        reader = threading.Thread(target=hand_over.flush, daemon=True)
        reader.start()
        reader.join(0.2)  # it waits for the lock now
        hand_over._held = None
    reader.join(5)
    assert lane.rows() == []


@pytest.mark.parametrize("clears", [False, True], ids=["suspend", "discard"])
def test_what_was_seen_before_the_journal_stops_belongs_to_the_time_before(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, clears: bool
) -> None:
    lane = build(DIGESTS)
    shop.digest(crypto)
    (lane.journal.discard if clears else lane.journal.suspend)()
    kept, status = len(lane.journal.records("security-sinks")), lane.journal.status()
    assert kept == (0 if clears else 1)
    assert status["recorded"] == {"security-sinks": 1}
    assert status["droppedEvents"] == 0


def test_rows_past_the_bound_are_counted_as_dropped(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rows, "RING_CAPACITY", 3)
    lane = build(DIGESTS)
    for _ in range(5):
        shop.digest(crypto)
    shown = [lane.journal.status()["dropped"] for _ in range(2)]
    assert shown == [{"security-sinks": 2}] * 2
    assert len(lane.rows()) == 3
    assert lane.lane.rows.dropped("security-sinks") == 2


# ---- groups ----


def test_a_group_may_record_several_kinds(build: Callable[..., Lane], crypto: ModuleType) -> None:
    ciphers = Watch(CRYPTO, "cipher", _weak, NAME, kind=WEAK_CIPHER)
    lane = build(GroupSpec("weak-algorithms", "weak algorithms", WEAK_DIGEST, (*DIGESTS.watches, ciphers)))
    crypto.digest("MD5")
    crypto.cipher("DES")
    assert [(row["kind"], row["target"]) for row in lane.rows()] == [("weak digest", "MD5"), ("weak cipher", "DES")]


# ported: SecuritySinksTests.aSwitchedOffGroupRecordsNothingAndTheOthersStillDo
def test_a_switched_off_group_records_nothing_and_the_others_still_do(
    build: Callable[..., Lane], crypto: ModuleType
) -> None:
    lane = build(RENAMED, CIPHERS)
    crypto.digest("MD5")
    crypto.cipher("DES")
    assert lane.status().reason == f"{CRYPTO}.digest has no parameter named algorithm"
    assert lane.status("weak-ciphers").reason is None
    assert [row["kind"] for row in lane.rows()] == ["weak cipher"]


# ported: SecuritySinksTests.aGroupsErrorBudgetSwitchesThatGroupOffAloneAndNeverRequestValueMatching
def test_a_groups_error_budget_switches_that_group_off_alone_and_never_request_value_matching(
    build: Callable[..., Lane], crypto: ModuleType
) -> None:
    lane = build(DIGESTS, CIPHERS, request_values=True)
    for _ in range(checks.MAX_ERRORS - 1):
        crypto.digest("broken")
    before = lane.status().reason
    crypto.digest("MD5")
    crypto.digest("broken")
    crypto.cipher("broken")
    lane.lane.switch("security-sinks", False)
    lane.lane.switch("security-sinks", True)
    crypto.digest("MD5")
    crypto.cipher("DES")
    assert before is None
    assert lane.status().reason == "switched off after 100 internal errors, the last: ValueError"
    assert (lane.status().errors, lane.status("weak-ciphers").errors) == (100, 1)
    assert lane.status("weak-ciphers").reason is None
    assert lane.lane._matcher is not None
    assert lane.lane._matcher.enabled is True
    assert [row["kind"] for row in lane.rows()] == ["weak digest", "weak cipher"]


def test_a_spent_group_gives_its_tool_id_back_at_the_next_request(
    build: Callable[..., Lane], crypto: ModuleType
) -> None:
    lane = build(DIGESTS)
    for _ in range(checks.MAX_ERRORS):
        crypto.digest("broken")
    held = _ids()
    lane.lane.request_started()
    assert held == ["sharpit", None]
    assert _ids() == [None, None]


def test_the_hosts_own_recursion_limit_does_not_use_up_a_groups_budget(
    build: Callable[..., Lane], crypto: ModuleType
) -> None:
    lane = build(DIGESTS)
    for _ in range(checks.MAX_ERRORS + 1):
        crypto.digest("deep")
    crypto.digest("broken")
    crypto.digest("MD5")
    assert lane.status().errors == 1
    assert len(lane.rows()) == 1


def test_an_argument_of_another_type_is_counted(build: Callable[..., Lane], crypto: ModuleType) -> None:
    lane = build(DIGESTS)
    crypto.digest(b"MD5")
    assert lane.status().unread == 1
    assert lane.rows() == []


# ---- the two switches ----


# ported: SecuritySinksTests.nothingIsRecordedWhileTheSensorIsNotEnabled
@pytest.mark.parametrize("request_values", [False, True])
def test_nothing_is_recorded_watched_or_hooked_while_the_sensor_is_not_enabled(
    build: Callable[..., Lane], crypto: ModuleType, request_values: bool
) -> None:
    lane = build(DIGESTS, configured=("processes",), request_values=request_values)
    lane.lane.switch("security-sinks", False)
    lane.lane.request_started()
    crypto.digest("MD5")
    ids = _ids()
    lane.lane.switch("security-sinks", True)
    crypto.digest("MD5")
    assert ids == [None, None]
    assert len(lane.rows()) == 1


def test_without_a_configured_sensor_there_is_no_lane() -> None:
    assert build_lane((), RuntimeJournal(), lambda path: path) is None


def test_the_checks_alone_install_no_audit_hook(build: Callable[..., Lane], crypto: ModuleType) -> None:
    lane = build(DIGESTS)
    crypto.digest("MD5")
    assert lane.hooks == []
    assert len(lane.rows()) == 1


# ported: SecuritySinksTests.requestValueMatchingFollowsTheSensorsBitNotItsChecks
def test_request_value_matching_follows_the_sensors_switch_not_its_checks(
    build: Callable[..., Lane], crypto: ModuleType
) -> None:
    lane = build(RENAMED, request_values=True)
    matcher = lane.lane._matcher
    assert matcher is not None
    on = matcher.enabled
    lane.lane.switch("security-sinks", False)
    assert lane.status().reason is not None
    assert (on, matcher.enabled) == (True, False)


@pytest.mark.parametrize("stop", ["pause", "switch", "detach"])
def test_every_way_of_stopping_the_sensor_frees_the_tool_id(
    build: Callable[..., Lane], crypto: ModuleType, stop: str
) -> None:
    lane = build(DIGESTS)
    during = _ids()
    if stop == "pause":
        lane.lane.pause("security-sinks")
    elif stop == "switch":
        lane.lane.switch("security-sinks", False)
    else:
        lane.lane.detach()
    after = _ids()
    crypto.digest("MD5")
    assert during == ["sharpit", None]
    assert after == [None, None]
    assert lane.rows() == []


@pytest.mark.parametrize("stop", ["pause", "switch", "detach"])
def test_a_call_in_progress_publishes_nothing_once_the_sensor_is_off(
    build: Callable[..., Lane], crypto: ModuleType, stop: str
) -> None:
    reading, off = threading.Event(), threading.Event()

    def slow(name: str) -> str:
        reading.set()
        off.wait(5)
        return name

    lane = build(GroupSpec("weak-digests", "weak digests", WEAK_DIGEST, (Watch(CRYPTO, "digest", slow, NAME),)))
    call = threading.Thread(target=crypto.digest, args=("MD5",), daemon=True)
    call.start()
    begun = reading.wait(5)
    if stop == "detach":
        lane.lane.detach()
    elif stop == "pause":
        lane.lane.pause("security-sinks")
    else:
        lane.lane.switch("security-sinks", False)
    off.set()
    call.join(5)
    assert begun
    assert lane.rows() == []
    assert lane.journal.records("security-sinks") == ()


# ---- a function replaced after it was first watched ----


def _replaced(lane: Lane) -> tuple[str, ...]:
    return lane.status().replaced


@pytest.mark.parametrize("switched", [False, True], ids=["before-a-switch", "after-a-switch"])
def test_a_reload_with_the_old_function_still_in_use_is_said(
    build: Callable[..., Lane], crypto: ModuleType, switched: bool
) -> None:
    lane = build(DIGESTS)
    before, old = _replaced(lane), [crypto.digest]
    exec("def digest(name):\n    return name\n", crypto.__dict__)
    if switched:
        lane.lane.switch("security-sinks", False)
        lane.lane.switch("security-sinks", True)
    during = _replaced(lane)
    old.clear()
    if not switched:
        lane.lane.request_started()
    assert before == ()
    assert during == (f"{CRYPTO}.digest",)
    assert _replaced(lane) == ()


@pytest.mark.parametrize("python", [True, False], ids=["function", "object"])
def test_a_wrapper_installed_later_is_said(build: Callable[..., Lane], crypto: ModuleType, python: bool) -> None:
    lane, inner = build(DIGESTS), crypto.digest
    crypto.__dict__["digest"] = (lambda *args: inner(*args)) if python else functools.partial(inner)
    assert _replaced(lane) == (f"{CRYPTO}.digest",)
