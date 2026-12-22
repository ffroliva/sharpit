"""The security checks: rows of watched calls, attributed, switched per group and apart from request-value matching.

No library is watched in production yet: every group here watches a function defined in the test.
"""

from __future__ import annotations

import functools
import os
import sys
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import pytest

from sharpit.engine.capture import frames
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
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
import functools
from concurrent.futures import ThreadPoolExecutor

def digest(crypto, name="MD5"):
    return crypto.digest(name)

def through(library, crypto, name="MD5"):
    return library.digest(crypto, name)

def dispatched(crypto):
    return functools.singledispatch(crypto.digest)("MD5")

def pooled(crypto):
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(crypto.digest, "MD5").result()
"""


def _module(name: str, filename: str, source: str) -> ModuleType:
    module = ModuleType(name)
    exec(compile(source, filename, "exec"), module.__dict__)
    return module


def _weak(name: str) -> str | None:
    if name == "broken":
        raise ValueError(f"cannot read {name}")
    if name == "deep":
        raise RecursionError
    return name if name.startswith(("MD5", "DES")) else None


DIGESTS = GroupSpec("weak-digests", "weak digests", WEAK_DIGEST, (Watch(CRYPTO, "digest", _weak, (Argument("name"),)),))
CIPHERS = GroupSpec("weak-ciphers", "weak ciphers", WEAK_CIPHER, (Watch(CRYPTO, "cipher", _weak, (Argument("name"),)),))
RENAMED = GroupSpec(
    "weak-digests", "weak digests", WEAK_DIGEST, (Watch(CRYPTO, "digest", _weak, (Argument("algorithm"),)),)
)


@pytest.fixture
def crypto() -> Iterator[ModuleType]:
    source = "def digest(name):\n    return name\n\ndef cipher(name):\n    return name\n"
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
    assert [row["callSite"] for row in lane.rows()] == ["shop:digest"]


# ported: SecuritySinksTests.anImmediateCallerInTheJdkIsTheJdksOwnUseAndIsNotAttributed
def test_a_call_made_through_functools_is_the_callers_own(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.dispatched(crypto)
    assert [(row["origin"], row["callSite"]) for row in lane.rows()] == [("application", "shop:dispatched")]
    assert lane.status().runtime_calls == 0


def test_a_function_handed_to_a_thread_pool_is_still_listed(
    build: Callable[..., Lane], crypto: ModuleType, shop: ModuleType
) -> None:
    lane = build(DIGESTS)
    shop.pooled(crypto)
    found = [(row["origin"], row["callSite"], row["location"].split(":")[0]) for row in lane.rows()]
    assert found == [("library", None, "concurrent.futures.thread")]


@pytest.mark.parametrize(
    ("filename", "runtime", "hands_over"),
    [
        (functools.__file__, True, True),
        (os.path.join(STDLIB, "uuid.py"), True, False),
        ("<frozen importlib._bootstrap>", True, False),
        (frames.__file__, True, False),
        (os.path.join(PACKAGES, "functools.py"), False, False),
        (os.path.join(os.getcwd(), "functools.py"), False, False),
        ("<string>", False, False),
    ],
    ids=["functools", "standard-library", "frozen", "sharpit", "package", "application", "exec"],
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


# ---- groups ----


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
