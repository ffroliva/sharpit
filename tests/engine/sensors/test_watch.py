"""The process-wide watch: one tool id, local events on named functions, nothing raised into or kept from the host.

Only functions defined here are watched, on the running interpreter's own ``sys.monitoring``.
"""

from __future__ import annotations

import contextlib
import gc
import importlib.machinery
import importlib.util
import subprocess
import sys
import threading
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import FrameType, ModuleType
from typing import Any

import pytest
from tests.engine.sensors.own_code import as_own

from sharpit.engine.capture.correlation import REQUEST, RequestInfo, internal
from sharpit.engine.sensors.allocator import TOOL_IDS, MonitoringToolAllocator
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.sinks.watch import IDS_TAKEN, Argument, StandIn, Watch, WatchHub, find

LIBRARY = "sharpit_test_library"
SOURCE = """
import asyncio

def new(name, data=b"", *rest, **options):
    return ("new", name)

def closed(name):
    return (lambda: name)()

async def send(name):
    return ("sent", name)

def each(name):
    yield name

def feature(name, state):
    return state

def digest(name, *args, **kwargs):
    return name

def strict(name, *, usedforsecurity=True):
    return name

def seal(key, algorithm, mode):
    return "sealed"

def nested(name):
    return new(name)

class Cipher:
    def __init__(self, name):
        self.name = name

    @staticmethod
    def static(name):
        return name

    @classmethod
    def klass(cls, name):
        return name

class Base:
    def check(self, name):
        return name

    async def wait(self, name):
        return name

class Plain(Base):
    def run(self, name):
        return self.check(name)

class Async(Base):
    async def run(self, name):
        return self.check(name)
"""


def _library(name: str = LIBRARY, source: str = SOURCE) -> ModuleType:
    module = ModuleType(name)
    exec(compile(source, f"{name}.py", "exec"), module.__dict__)
    sys.modules[name] = module
    return module


@pytest.fixture
def library() -> Iterator[ModuleType]:
    yield _library()
    sys.modules.pop(LIBRARY, None)


@pytest.fixture(autouse=True)
def _free_ids() -> Iterator[None]:
    before = [sys.monitoring.get_tool(i) for i in TOOL_IDS]
    if before != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    yield
    left = [sys.monitoring.get_tool(i) for i in TOOL_IDS]
    for tool_id, owner in zip(TOOL_IDS, left, strict=True):
        if owner is not None:
            sys.monitoring.free_tool_id(tool_id)
    assert left == before


@pytest.fixture
def hub() -> Iterator[WatchHub]:
    made = WatchHub(MonitoringToolAllocator())
    yield made
    for ref in list(made._watchers.values()):
        if (watcher := ref()) is not None:
            made.disable(watcher)


def _same(value: Any) -> Any:
    return value


def watch(qualname: str = "new", argument: str = "name", module: str = LIBRARY, **options: Any) -> Watch:
    return Watch(module, qualname, _same, (Argument(argument, **options),))


class Recorder:
    def __init__(self, *watches: Watch, context_id: str = "app", on_seen: Callable[[Any], None] | None = None) -> None:
        self.context_id = context_id
        self.watches = watches or (watch(),)
        self.spent = False
        self.values: list[Any] = []
        self.callers: list[str | None] = []
        self.skipped = 0
        self.errors: list[str] = []
        self.gaps = Counter[str]()
        self.reason: str | None = "never settled"
        self.waiting: tuple[str, ...] = ("never settled",)
        self._on_seen = on_seen and as_own(on_seen)

    def settled(self, reason: str | None, waiting: tuple[str, ...], _codes: object = ()) -> None:
        self.reason, self.waiting = reason, waiting

    @as_own
    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None:
        self.values.append(watch.read(*values))
        self.callers.append(caller.f_code.co_name if caller is not None else None)
        if self._on_seen is not None:
            self._on_seen(*values)

    def unread(self, _caller: FrameType | None) -> None:
        self.skipped += 1

    @as_own
    def failed(self, error: Exception) -> None:
        self.errors.append(type(error).__name__)


def _ids() -> list[str | None]:
    return [sys.monitoring.get_tool(i) for i in TOOL_IDS]


def _request(context_id: str) -> RequestInfo:
    return RequestInfo("00000000000000ab", context_id, "GET", "/", None, 0, None)


# ---- what a watch sees ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("qualname", ["new", "closed", "Cipher", "Cipher.static", "Cipher.klass"])
def test_a_watched_call_hands_over_the_named_argument(hub: WatchHub, library: ModuleType, qualname: str) -> None:
    named = "Cipher.__init__" if qualname == "Cipher" else qualname
    recorder = Recorder(watch(named))
    hub.enable(recorder)
    target: Any = library
    for part in qualname.split("."):
        target = getattr(target, part)

    target("md5")

    assert recorder.values == ["md5"]
    assert recorder.callers == ["test_a_watched_call_hands_over_the_named_argument"]
    assert recorder.reason is None
    assert recorder.waiting == ()


def test_only_the_watched_function_is_seen(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    library.closed("other")
    library.new("md5")
    assert recorder.values == ["md5"]


def test_a_value_that_is_not_an_exact_built_in_is_counted_and_never_touched(hub: WatchHub, library: ModuleType) -> None:
    ran: list[str] = []

    class Loud(type):
        def __eq__(cls, other: object) -> bool:
            ran.append("__eq__")
            return True

        __hash__ = type.__hash__

    class Name(str, metaclass=Loud):
        def __str__(self) -> str:
            ran.append("__str__")
            return "md5"

        def __hash__(self) -> int:
            ran.append("__hash__")
            return 1

    recorder = Recorder()
    hub.enable(recorder)
    library.new(Name("md5"))
    library.new(None)
    library.new("sha1")
    assert ran == []
    assert recorder.skipped == 2
    assert recorder.values == ["sha1"]


def test_a_watch_reads_built_in_types_only() -> None:
    refused = ""
    try:
        watch(accepts=(str, ModuleType))
    except ValueError as error:
        refused = str(error)
    assert "exact built-in types only" in refused
    assert Argument("name", (bool, int)).accepts == (bool, int)


def test_sharpits_own_work_is_not_seen_and_the_hosts_is(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    with internal():
        library.new("own")
    library.new("host")
    assert recorder.values == ["host"]


def _all(*values: Any) -> tuple[Any, ...]:
    return values


SECURITY = Argument("usedforsecurity", (bool, int), optional=True)


def test_several_arguments_are_handed_over_in_order(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(Watch(LIBRARY, "feature", _all, (Argument("name"), Argument("state", (bool, int)))))
    hub.enable(recorder)
    library.feature("external", True)
    library.feature(state=0, name="external")
    library.feature("external", object())
    assert recorder.values == [("external", True), ("external", 0)]
    assert recorder.skipped == 1


@pytest.mark.parametrize("qualname", ["digest", "strict"], ids=["key", "parameter"])
def test_an_optional_argument_is_read_as_a_key_or_as_a_parameter(
    hub: WatchHub, library: ModuleType, qualname: str
) -> None:
    recorder = Recorder(Watch(LIBRARY, qualname, _all, (Argument("name"), SECURITY)))
    hub.enable(recorder)
    getattr(library, qualname)("md5", usedforsecurity=False)
    getattr(library, qualname)("md5")
    getattr(library, qualname)("md5", usedforsecurity="no")
    assert recorder.values == [("md5", False), ("md5", None if qualname == "digest" else True)]
    assert recorder.skipped == 1


def test_hashlib_new_is_read_with_its_keyword(hub: WatchHub) -> None:
    import hashlib

    recorder = Recorder(Watch("hashlib", "new", _all, (Argument("name"), SECURITY)))
    hub.enable(recorder)
    hashlib.new("md5", b"text", usedforsecurity=False)
    hashlib.new("sha256", b"text")
    assert recorder.values == [("md5", False), ("sha256", None)]


def test_a_keyword_lookup_runs_no_comparison_of_the_hosts(hub: WatchHub, library: ModuleType) -> None:
    ran: list[str] = []

    class Key(str):
        def __hash__(self) -> int:
            return str.__hash__(self)

        def __eq__(self, other: object) -> bool:
            ran.append("__eq__")
            return str.__eq__(self, other)

    options = {Key("usedforsecurity"): False}
    recorder = Recorder(Watch(LIBRARY, "digest", _all, (Argument("name"), SECURITY)))
    library.digest("md5", **options)  # Python itself compares the key with the parameter names
    unwatched = list(ran)
    hub.enable(recorder)
    library.digest("md5", **options)
    assert ran == unwatched * 2
    assert recorder.values == [("md5", None)]


def test_the_name_of_a_type_is_read_and_the_object_is_not(hub: WatchHub, library: ModuleType) -> None:
    ran: list[str] = []

    class Loud(type):
        @property
        def __name__(cls) -> str:  # type: ignore[override]
            ran.append("__name__")
            return "Quiet"

    class TripleDES(metaclass=Loud):
        def __getattribute__(self, name: str) -> Any:
            ran.append(name)
            return object.__getattribute__(self, name)

    class ECB:
        pass

    recorder = Recorder(Watch(LIBRARY, "seal", _all, (Argument("algorithm", None), Argument("mode", None))))
    hub.enable(recorder)
    library.seal(b"key", TripleDES(), ECB())
    assert recorder.values == [("TripleDES", "ECB")]
    assert ran == []


def test_a_watch_without_arguments_reads_no_local(
    hub: WatchHub, library: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Frame:
        f_back = None

        @property
        def f_locals(self) -> dict[str, Any]:
            read.append("f_locals")
            return {}

    read: list[str] = []
    recorder = Recorder(Watch(LIBRARY, "seal", lambda: "DES"))
    hub.enable(recorder)
    library.seal(b"key", None, None)
    hub._deliver(next(iter(hub._watched.values())), recorder, 0, Frame())  # type: ignore[arg-type]
    assert recorder.values == ["DES", "DES"]
    assert read == []


def test_a_call_from_the_watched_package_itself_can_be_left_out(hub: WatchHub, library: ModuleType) -> None:
    arguments = (Argument("name"),)
    outside, every = Recorder(Watch(LIBRARY, "new", _same, arguments, own_calls=False)), Recorder()
    hub.enable(outside)
    hub.enable(every)
    library.nested("inside")
    library.new("outside")
    assert outside.values == ["outside"]
    assert every.values == ["inside", "outside"]


def test_two_functions_with_equal_code_are_told_apart(hub: WatchHub, monkeypatch: pytest.MonkeyPatch) -> None:
    source, copies = compile("def new(name): return name", "<library>", "exec"), ("first_copy", "second_copy")
    for name in copies:
        module = ModuleType(name)
        exec(source, module.__dict__)
        monkeypatch.setitem(sys.modules, name, module)
    first, second = (sys.modules[name].new for name in copies)
    second.__code__ = second.__code__.replace()  # equal, and another object
    recorders = [Recorder(watch(module=name)) for name in copies]
    for recorder in recorders:
        hub.enable(recorder)
    first("one")
    second("two")
    assert first.__code__ == second.__code__
    assert [recorder.values for recorder in recorders] == [["one"], ["two"]]


def test_a_watch_of_requests_only_leaves_out_every_other_call(hub: WatchHub, library: ModuleType) -> None:
    arguments = (Argument("name"),)
    requests, every = Recorder(Watch(LIBRARY, "new", _same, arguments, requests_only=True)), Recorder()
    hub.enable(requests)
    hub.enable(every)
    library.new("startup")
    token = REQUEST.set(_request("app"))
    try:
        library.new("request")
    finally:
        REQUEST.reset(token)
    assert requests.values == ["request"]
    assert every.values == ["startup", "request"]


def test_a_module_the_host_blocked_asks_for_no_new_look(hub: WatchHub, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    monkeypatch.setitem(sys.modules, LIBRARY, None)  # how an import is blocked
    assert hub._changed() is False


# ---- the host is never disturbed --------------------------------------------------------------------------------


def test_a_raising_reader_never_reaches_the_host(hub: WatchHub, library: ModuleType) -> None:
    def boom(_value: Any) -> None:
        raise RuntimeError("reader")

    recorder = Recorder(on_seen=boom)
    hub.enable(recorder)
    answers = [library.new("md5"), library.new("sha1")]
    assert answers == [("new", "md5"), ("new", "sha1")]
    assert recorder.values == ["md5", "sha1"]  # the second call too: an error never disables the event
    assert recorder.errors == ["RuntimeError", "RuntimeError"]
    assert recorder.gaps["errors"] == 2


def test_a_watcher_that_cannot_even_count_its_error_never_reaches_the_host(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(on_seen=lambda _value: 1 / 0)

    def broken(_error: Exception) -> None:
        raise RuntimeError("counter")

    recorder.failed = as_own(broken)  # type: ignore[method-assign]
    hub.enable(recorder)
    assert library.new("md5") == ("new", "md5")
    assert library.new("sha1") == ("new", "sha1")
    assert recorder.values == ["md5", "sha1"]


def test_one_watchers_error_does_not_silence_another(hub: WatchHub, library: ModuleType) -> None:
    failing, working = Recorder(on_seen=lambda _value: 1 / 0), Recorder()
    hub.enable(failing)
    hub.enable(working)
    library.new("md5")
    assert failing.errors == ["ZeroDivisionError"]
    assert failing.gaps["errors"] == 1
    assert working.values == ["md5"]


def test_the_callback_waits_for_no_lock(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    with hub._lock, hub._tools._lock:
        worker = threading.Thread(target=library.new, args=("md5",), daemon=True)
        worker.start()
        worker.join(5)
        stuck = worker.is_alive()
    worker.join(5)
    assert not stuck
    assert recorder.values == ["md5"]


@pytest.mark.parametrize("fails", [False, True], ids=["read", "error"])
def test_the_watched_calls_locals_are_freed_when_it_returns(hub: WatchHub, fails: bool) -> None:
    class Key:
        pass

    kept: list[weakref.ref[Key]] = []

    def make() -> Key:
        key = Key()
        kept.append(weakref.ref(key))
        return key

    module = _library(source="def new(name, make):\n    key = make()\n    return name\n")
    recorder = Recorder(on_seen=(lambda _value: 1 / 0) if fails else None)
    try:
        hub.enable(recorder)
        gc.disable()
        module.new("md5", make)
        alive = kept[0]()
    finally:
        gc.enable()
        sys.modules.pop(LIBRARY, None)
    assert recorder.values == ["md5"]
    assert alive is None


KEPT = """
def plain(name, key, box):
    alive = box(key)
    key = None
    return alive() is not None

def closed(name, key, box):
    held = lambda: (name, key)
    alive = box(key)
    key = None
    return alive() is not None

async def awaited(name, key, box):
    alive = box(key)
    key = None
    return alive() is not None
"""


def _kept(module: ModuleType, qualname: str) -> bool:
    """Whether the call's second argument outlives the variable that held it."""

    class Key:
        pass

    held = [Key()]
    made = getattr(module, qualname)("md5", held.pop(), weakref.ref)
    if qualname != "awaited":
        return made
    try:
        made.send(None)
    except StopIteration as done:
        return done.value
    return True


@pytest.mark.parametrize("fails", [False, True], ids=["read", "error"])
@pytest.mark.parametrize("qualname", ["plain", "closed", "awaited"])
def test_no_argument_is_kept_while_the_call_still_runs(hub: WatchHub, qualname: str, fails: bool) -> None:
    module = _library(source=KEPT)
    recorder = Recorder(watch(qualname), on_seen=(lambda _value: 1 / 0) if fails else None)
    try:
        unwatched = _kept(module, qualname)
        hub.enable(recorder)
        kept = _kept(module, qualname)
    finally:
        sys.modules.pop(LIBRARY, None)
    assert recorder.values == ["md5"]
    assert unwatched is False
    assert kept is False


def test_a_tool_that_kept_the_calls_locals_finds_them_unchanged(hub: WatchHub, library: ModuleType) -> None:
    # CPython calls the higher tool id first: this tool has the dictionary before the watch reads it
    start, tool_id, kept = sys.monitoring.events.PY_START, TOOL_IDS[1], []
    hub.enable(recorder := Recorder())
    sys.monitoring.use_tool_id(tool_id, "other")
    try:
        sys.monitoring.register_callback(tool_id, start, lambda *_event: kept.append(sys._getframe(1).f_locals))
        sys.monitoring.set_local_events(tool_id, library.new.__code__, start)
        library.new("md5", b"text")
        seen = [dict(found) for found in kept]
    finally:
        sys.monitoring.set_local_events(tool_id, library.new.__code__, 0)
        sys.monitoring.register_callback(tool_id, start, None)
        sys.monitoring.free_tool_id(tool_id)
    assert recorder.values == ["md5"]
    assert seen[0]["name"] == "md5"


# ---- exceptions that are not errors ---------------------------------------------------------------------------------


# ---- one busy flag with the audit hub ----------------------------------------------------------------------------


class AuditedSensor:
    name = "test"
    events = ("sharpit.test",)

    def __init__(self, on_event: Callable[[], object] | None = None) -> None:
        self.on_event = on_event

    def record(self, event: str, args: tuple[Any, ...]) -> list[dict[str, object]]:
        if self.on_event is not None:
            self.on_event()
        return [{"source": "test", "at": args[0]}]


class Rows(list[Any]):
    def offer(self, event: Any) -> bool:
        self.append(event["at"])
        return True


def test_an_audited_event_and_a_watched_call_inside_a_reader_are_not_seen(hub: WatchHub, library: ModuleType) -> None:
    hooks: list[Any] = []
    audit, rows, sensor = AuditHub(add_hook=hooks.append), Rows(), AuditedSensor()
    audit.enable(sensor, rows)  # type: ignore[arg-type]

    def read(_value: Any) -> None:
        hooks[0]("sharpit.test", ("inside",))
        library.new("inside")

    recorder = Recorder(on_seen=read)
    hub.enable(recorder)
    library.new("md5")
    hooks[0]("sharpit.test", ("after",))
    assert recorder.values == ["md5"]
    assert rows == ["after"]


def test_a_watched_call_inside_the_audit_dispatcher_is_not_seen(hub: WatchHub, library: ModuleType) -> None:
    hooks: list[Any] = []
    audit, rows = AuditHub(add_hook=hooks.append), Rows()
    sensor = AuditedSensor(lambda: library.new("inside"))
    audit.enable(sensor, rows)  # type: ignore[arg-type]
    recorder = Recorder()
    hub.enable(recorder)
    hooks[0]("sharpit.test", (1,))
    library.new("after")
    assert rows == [1]
    assert recorder.values == ["after"]


# ---- one tool id -------------------------------------------------------------------------------------------------


def test_two_contexts_share_one_tool_id_and_each_sees_its_own_requests(hub: WatchHub, library: ModuleType) -> None:
    first, second = Recorder(context_id="first"), Recorder(context_id="second")
    hub.enable(first)
    hub.enable(second)
    ids = _ids()
    token = REQUEST.set(_request("second"))
    try:
        library.new("requested")
    finally:
        REQUEST.reset(token)
    library.new("unowned")
    assert ids == ["sharpit", None]
    assert first.values == ["unowned"]
    assert second.values == ["requested", "unowned"]


def test_the_tool_id_is_released_when_the_last_watcher_leaves(hub: WatchHub, library: ModuleType) -> None:
    first, second = Recorder(), Recorder()
    hub.enable(first)
    hub.enable(second)
    hub.disable(first)
    during = _ids()
    library.new("md5")
    hub.disable(second)
    after = _ids()
    library.new("late")
    assert during == ["sharpit", None]
    assert after == [None, None]
    assert first.values == []
    assert second.values == ["md5"]


def test_a_function_nobody_watches_any_more_costs_nothing(hub: WatchHub, library: ModuleType) -> None:
    leaving, staying = Recorder(), Recorder(watch("Cipher.static"))
    hub.enable(leaving)
    hub.enable(staying)
    during = sys.monitoring.get_local_events(TOOL_IDS[0], library.new.__code__)
    hub.disable(leaving)
    after = sys.monitoring.get_local_events(TOOL_IDS[0], library.new.__code__)
    assert during == sys.monitoring.events.PY_START
    assert after == 0


def test_repeated_switching_leaves_no_event_set(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    for _ in range(3):
        hub.enable(recorder)
        library.new("md5")
        hub.disable(recorder)
    sys.monitoring.use_tool_id(TOOL_IDS[0], "probe")
    left = sys.monitoring.get_local_events(TOOL_IDS[0], library.new.__code__)
    sys.monitoring.free_tool_id(TOOL_IDS[0])
    assert recorder.values == ["md5"] * 3
    assert left == 0


def test_both_ids_taken_gives_a_reason_and_leaves_their_owners(hub: WatchHub, library: ModuleType) -> None:
    for tool_id in TOOL_IDS:
        sys.monitoring.use_tool_id(tool_id, "other")
    recorder = Recorder()
    try:
        hub.enable(recorder)
        owners = _ids()
        library.new("md5")
    finally:
        for tool_id in TOOL_IDS:
            sys.monitoring.free_tool_id(tool_id)
    assert recorder.reason == IDS_TAKEN
    assert owners == ["other", "other"]
    assert recorder.values == []


def test_a_watcher_with_nothing_to_watch_claims_no_id(
    hub: WatchHub, library: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = Recorder(watch(module="sharpit_test_absent"))
    missing = Recorder(watch("gone"))
    claims: list[None] = []
    claim = hub._tools.claim
    monkeypatch.setattr(hub._tools, "claim", lambda: claims.append(None) or claim())
    hub.enable(waiting)
    hub.enable(missing)
    ids = _ids()
    assert waiting.waiting == ("sharpit_test_absent",)
    assert missing.reason == f"{LIBRARY}.gone was not found"
    assert claims == []
    assert ids == [None, None]


def test_an_event_left_by_a_previous_owner_is_ignored(hub: WatchHub, library: ModuleType) -> None:
    start = sys.monitoring.events.PY_START
    sys.monitoring.use_tool_id(TOOL_IDS[0], "previous")
    sys.monitoring.set_local_events(TOOL_IDS[0], library.closed.__code__, start)
    sys.monitoring.free_tool_id(TOOL_IDS[0])
    recorder = Recorder()
    hub.enable(recorder)
    library.closed("stale")
    library.new("md5")
    assert recorder.values == ["md5"]
    assert recorder.errors == []


def test_a_monitoring_failure_gives_a_reason_and_frees_the_id(
    hub: WatchHub, library: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()

    def refuse(*_args: object) -> None:
        raise RuntimeError("refused")

    monkeypatch.setattr(sys.monitoring, "set_local_events", refuse)
    hub.enable(recorder)
    monkeypatch.undo()
    assert recorder.reason == "watching failed: RuntimeError"
    assert _ids() == [None, None]
    assert library.new("md5") == ("new", "md5")


# ---- finding a function ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("named", "reason"),
    [
        (watch("gone"), "{0}.gone was not found"),
        (watch("Gone.__init__"), "{0}.Gone.__init__ was not found"),
        (watch(argument="algorithm"), "{0}.new has no parameter named algorithm"),
        (watch(argument="rest"), "{0}.new has no parameter named rest"),
        (watch("closed", "on", optional=True), "{0}.closed has no parameter named on"),
        (watch("Cipher"), "{0}.Cipher is not a Python function, so its calls cannot be watched"),
        (watch("sqrt", "x", module="math"), "math.sqrt is not a Python function, so its calls cannot be watched"),
    ],
    ids=["function", "class", "argument", "variadic", "optional", "class-object", "built-in"],
)
def test_what_cannot_be_watched_says_why(library: ModuleType, named: Watch, reason: str) -> None:
    import math

    assert math.sqrt(4) == 2
    assert find(named) == reason.format(LIBRARY)
    assert find(watch()) is library.new.__code__


def test_a_lookup_runs_no_module_getattr(library: ModuleType) -> None:
    ran: list[str] = []
    library.__dict__["__getattr__"] = ran.append
    found = find(watch("deprecated"))
    assert found == f"{LIBRARY}.deprecated was not found"
    assert ran == []


def test_a_module_imported_later_is_watched_at_the_next_refresh(hub: WatchHub) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    hub.refresh()
    imported_by_the_hub = LIBRARY in sys.modules
    waiting = recorder.waiting
    try:
        module = _library()
        module.new("missed")
        hub.refresh()
        module.new("md5")
    finally:
        sys.modules.pop(LIBRARY, None)
    assert not imported_by_the_hub
    assert waiting == (LIBRARY,)
    assert recorder.waiting == ()
    assert recorder.values == ["md5"]


def test_a_module_still_being_imported_is_waited_for_not_given_up(hub: WatchHub) -> None:
    class Spec:
        _initializing = True

    module = _library(source="")
    module.__dict__["__spec__"] = Spec
    recorder = Recorder()
    try:
        hub.enable(recorder)
        during = (recorder.reason, recorder.waiting)
        Spec._initializing = False
        exec(SOURCE, module.__dict__)
        hub.refresh()
        module.new("md5")
    finally:
        sys.modules.pop(LIBRARY, None)
    assert during == (None, (LIBRARY,))
    assert recorder.values == ["md5"]


class _Loader:
    """Runs ``SOURCE`` as the module's body, and says so."""

    def __init__(self) -> None:
        self.ran = 0

    def create_module(self, _spec: object) -> None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        self.ran += 1
        exec(SOURCE, module.__dict__)


@pytest.fixture
def lazy(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, _Loader]:
    """The library as ``importlib.util.LazyLoader`` leaves it: in ``sys.modules``, its body not run yet."""
    inner = _Loader()
    loader = importlib.util.LazyLoader(inner)  # type: ignore[arg-type]
    module = importlib.util.module_from_spec(importlib.machinery.ModuleSpec(LIBRARY, loader))
    monkeypatch.setitem(sys.modules, LIBRARY, module)
    loader.exec_module(module)
    return module, inner


def test_a_module_loaded_lazily_is_waited_for_and_watched_once_it_ran(
    hub: WatchHub, lazy: tuple[ModuleType, _Loader]
) -> None:
    module, loader = lazy
    recorder = Recorder()
    hub.enable(recorder)
    hub.refresh()
    before = (recorder.reason, recorder.waiting)
    ran_by_the_hub = loader.ran
    module.new("missed")
    hub.refresh()
    module.new("md5")
    assert before == (None, (LIBRARY,))
    assert ran_by_the_hub == 0
    assert loader.ran == 1
    assert recorder.waiting == ()
    assert recorder.values == ["md5"]


def test_a_module_not_run_yet_asks_for_no_new_look(
    hub: WatchHub, lazy: tuple[ModuleType, _Loader], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    looks: list[None] = []
    settle = hub._settle
    monkeypatch.setattr(hub, "_settle", lambda: looks.append(None) or settle())
    hub.refresh()
    hub.refresh()
    unchanged = len(looks)
    lazy[0].new("missed")
    hub.refresh()
    hub.refresh()
    assert unchanged == 0
    assert len(looks) == 1


def test_a_loaded_module_beside_a_missing_one_is_watched(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(watch(module="sharpit_test_absent"), watch())
    hub.enable(recorder)
    library.new("md5")
    assert recorder.values == ["md5"]
    assert recorder.waiting == ("sharpit_test_absent",)


# ---- coroutines and generators beside a tool that listens to handled exceptions -----------------------------------


@pytest.fixture
def exception_tool() -> Iterator[Callable[[bool], None]]:
    handled = sys.monitoring.events.EXCEPTION_HANDLED
    sys.monitoring.use_tool_id(TOOL_IDS[1], "other")

    def listen(on: bool) -> None:
        sys.monitoring.set_events(TOOL_IDS[1], handled if on else 0)

    yield listen
    listen(False)
    sys.monitoring.free_tool_id(TOOL_IDS[1])


@pytest.mark.parametrize("qualname", ["send", "each"])
def test_a_resumable_function_is_refused_only_while_another_tool_handles_exceptions(
    hub: WatchHub, library: ModuleType, exception_tool: Callable[[bool], None], qualname: str
) -> None:
    def run(name: str) -> None:
        made = getattr(library, qualname)(name)
        with contextlib.suppress(StopIteration):
            made.send(None)
        made.close()

    exception_tool(True)
    recorder, plain = Recorder(watch(qualname)), Recorder()
    hub.enable(recorder)
    hub.enable(plain)
    refused = recorder.reason
    run("refused")
    library.new("plain")
    exception_tool(False)
    hub.refresh()
    run("watched")
    exception_tool(True)
    hub.refresh()
    run("refused again")
    assert refused is not None
    assert "is a coroutine or a generator" in refused
    assert recorder.values == ["watched"]
    assert recorder.reason == refused
    assert plain.values == ["plain"]


STAND_IN = StandIn("Async.check", "Plain")


def _stood_in(stand_in: StandIn = STAND_IN) -> Watch:
    return replace(watch("Async.run"), stand_in=stand_in)


def _drive(made: Any) -> None:
    with contextlib.suppress(StopIteration):
        made.send(None)


def test_a_refused_coroutine_is_seen_through_its_stand_in(
    hub: WatchHub, library: ModuleType, exception_tool: Callable[[bool], None]
) -> None:
    recorder = Recorder(_stood_in())
    exception_tool(True)
    hub.enable(recorder)
    reasons = [recorder.reason]
    _drive(library.Async().run("beside"))
    library.Plain().run("of the other class")
    exception_tool(False)
    hub.refresh()
    reasons.append(recorder.reason)
    _drive(library.Async().run("alone"))
    library.Async().check("not a call of the coroutine")
    assert reasons == [None, None]
    assert recorder.values == ["beside", "alone"]


def test_a_coroutine_that_can_be_watched_is_watched_itself(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder(_stood_in())
    hub.enable(recorder)
    library.Async().run("made and never run").close()
    library.Async().check("stand-in")
    _drive(library.Async().run("run"))
    assert recorder.values == ["run"]


@pytest.mark.parametrize(
    "stand_in",
    [StandIn("Async.absent", "Plain"), StandIn("Async.wait", "Plain"), STAND_IN],
    ids=["missing", "a coroutine too", "overridden"],
)
def test_a_coroutine_without_a_usable_stand_in_stays_refused(
    hub: WatchHub, library: ModuleType, exception_tool: Callable[[bool], None], stand_in: StandIn
) -> None:
    class Own(library.Async):
        def check(self, name: str) -> str:  # its calls would not reach the function that is watched
            return name

    exception_tool(True)
    recorder = Recorder(_stood_in(stand_in))
    hub.enable(recorder)
    assert recorder.reason is not None
    assert "Async.run is a coroutine or a generator" in recorder.reason
    assert Own.__name__ == "Own"  # alive until here


@pytest.mark.parametrize("beside", [False, True], ids=["watched", "refused"])
def test_a_request_looks_again_only_when_something_changed(
    hub: WatchHub,
    library: ModuleType,
    exception_tool: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
    beside: bool,
) -> None:
    exception_tool(beside)
    recorder = Recorder(watch("send"))
    hub.enable(recorder)
    looks: list[None] = []
    settle = hub._settle
    monkeypatch.setattr(hub, "_settle", lambda: looks.append(None) or settle())
    hub.refresh()
    hub.refresh()
    unchanged = len(looks)
    exception_tool(not beside)
    hub.refresh()
    hub.refresh()
    assert unchanged == 0
    assert len(looks) == 1


def test_a_tool_that_leaves_while_a_request_looks_never_reaches_the_request(
    hub: WatchHub, library: ModuleType, exception_tool: Callable[[bool], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(_tool_id: int) -> int:
        raise ValueError("tool is not in use")

    recorder = Recorder(watch("send"))
    hub.enable(recorder)
    raised = ""
    with monkeypatch.context() as patched:
        patched.setattr(sys.monitoring, "get_events", gone)
        try:
            hub.refresh()
        except ValueError as error:
            raised = str(error)
    hub.refresh()
    assert raised == ""
    assert recorder.reason is None


# ---- nothing is kept alive -----------------------------------------------------------------------------------------


@pytest.mark.uncovered  # coverage keeps every code object it has seen
def test_a_reloaded_module_is_freed_and_its_new_function_watched(hub: WatchHub) -> None:
    recorder = Recorder()
    old = _library()
    hub.enable(recorder)
    old.new("before")
    gone = weakref.ref(old)
    try:
        module = _library()
        del old
        gc.collect()
        hub.refresh()
        module.new("after")
    finally:
        sys.modules.pop(LIBRARY, None)
    assert gone() is None
    assert recorder.values == ["before", "after"]


def test_a_dropped_watcher_is_freed_and_its_id_released(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    library.new("md5")
    seen, claimed = list(recorder.values), _ids()
    gone = weakref.ref(recorder)
    del recorder
    gc.collect()
    assert seen == ["md5"]
    assert claimed == ["sharpit", None]
    assert gone() is None
    assert _ids() == [None, None]


def test_a_spent_watcher_is_unwatched_at_the_next_refresh(hub: WatchHub, library: ModuleType) -> None:
    recorder = Recorder()
    hub.enable(recorder)
    library.new("md5")
    recorder.spent = True
    library.new("skipped")
    hub.recheck()
    hub.refresh()
    assert recorder.values == ["md5"]
    assert _ids() == [None, None]


# ---- a forked child -------------------------------------------------------------------------------------------------

FORKED = """
import os, sys, threading, time, types
from sharpit.engine.sensors.sinks.watch import Watch, hub

module = types.ModuleType("forked_library")
exec("def new(): pass", module.__dict__)
sys.modules["forked_library"] = module

class Watcher:
    context_id, spent, watches = "app", False, (Watch("forked_library", "new", lambda: None),)
    def settled(self, *_state): pass

def hold():
    with hub._lock:
        held.set()
        time.sleep(0.3)

held = threading.Event()
threading.Thread(target=hold).start()
held.wait()
child = os.fork()
if child == 0:
    import signal
    signal.alarm(5)
    watcher = Watcher()
    hub.enable(watcher)
    os._exit(0 if sys.monitoring.get_tool(3) == "sharpit" else 1)
print(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="no fork on Windows")
def test_a_child_forked_during_a_switch_can_still_switch() -> None:
    done = subprocess.run([sys.executable, "-c", FORKED], capture_output=True, text=True, timeout=30, check=False)
    assert done.stdout.strip() == "0", done.stderr
