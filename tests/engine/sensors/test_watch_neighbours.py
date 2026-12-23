"""The watch beside what else observes a process: the pytest plugin, coverage, a debugger, a profiler, another tool.

Each neighbour runs the same calls without and with the watch, and must report the same about the watched library. The
watch's own frames can appear in a trace or a profile that covers every file, as any library's do.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType, ModuleType
from typing import Any

import pytest

from sharpit.engine.capture.correlation import TEST
from sharpit.engine.sensors.allocator import TOOL_IDS, MonitoringToolAllocator, allocator
from sharpit.engine.sensors.sinks.watch import Argument, Watch, WatchHub
from sharpit.pytest_plugin.swallowed import MonitoringCapture

LIBRARY = "sharpit_test_neighbour"
SOURCE = """
def new(name, key=None):
    size = 1
    size += len(name)
    return size

async def send(name):
    return name

def careless(name):
    try:
        raise ValueError(name)
    except Exception:
        pass
    return new(name)
"""


class Recorder:
    context_id, spent = "app", False

    def __init__(self, qualname: str = "new") -> None:
        self.watches = (Watch(LIBRARY, qualname, lambda name: name, (Argument("name"),)),)
        self.values: list[str] = []
        self.reason: str | None = "never settled"

    def settled(self, reason: str | None, _waiting: object, _codes: object = ()) -> None:
        self.reason = reason

    def seen(self, watch: Watch, values: tuple[Any, ...], _caller: object, _request: object) -> None:
        self.values.append(watch.read(*values))

    def unread(self, _caller: FrameType | None) -> None:
        self.values.append("unread")

    def failed(self, error: BaseException) -> None:
        self.values.append(type(error).__name__)


@pytest.fixture
def library(tmp_path: Path) -> Iterator[ModuleType]:
    if [sys.monitoring.get_tool(i) for i in TOOL_IDS] != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    module = ModuleType(LIBRARY)
    path = tmp_path / f"{LIBRARY}.py"  # an application's file: the pytest plugin reads the clause there
    path.write_text(SOURCE, encoding="utf-8")
    exec(compile(SOURCE, str(path), "exec"), module.__dict__)
    sys.modules[LIBRARY] = module
    yield module
    sys.modules.pop(LIBRARY, None)


@contextlib.contextmanager
def _watching(watched: bool, tools: MonitoringToolAllocator, *recorders: Recorder) -> Iterator[None]:
    hub = WatchHub(tools)
    for recorder in recorders if watched else ():
        hub.enable(recorder)
    try:
        yield
    finally:
        for recorder in recorders:
            hub.disable(recorder)


@pytest.mark.parametrize("plugin_first", [True, False])
def test_the_pytest_plugin_reports_the_same_beside_the_watch(library: ModuleType, plugin_first: bool) -> None:
    reported: dict[bool, list[str]] = {False: [], True: []}
    plain, coroutine = Recorder(), Recorder("send")
    token = TEST.set(("test_shop", 1, "call"))
    ids: list[str | None] = []
    refused = ""
    try:
        for watched in (False, True):
            capture = MonitoringCapture()
            sink = reported[watched]
            if plugin_first:
                capture.attach(lambda _tag, fact, sink=sink: sink.append(fact.type_name))
            with _watching(watched, allocator, plain, coroutine):
                if not plugin_first:
                    capture.attach(lambda _tag, fact, sink=sink: sink.append(fact.type_name))
                ids = [sys.monitoring.get_tool(i) for i in TOOL_IDS]
                library.careless("md5")
                refused = str(coroutine.reason)
                capture.detach()
    finally:
        TEST.reset(token)
    assert ids == ["sharpit", "sharpit"]
    assert reported[False] == ["ValueError"]
    assert reported[True] == reported[False]
    assert plain.values == ["md5"]
    assert ("handled exceptions" in refused) is plugin_first


def _events(install: Callable[[Any], None], library: ModuleType, *, write: bool = False) -> list[tuple[Any, ...]]:
    events: list[tuple[Any, ...]] = []

    def hook(frame: FrameType, event: str, _arg: object) -> Any:
        if frame.f_code is library.new.__code__:
            events.append((event, frame.f_lineno, {**frame.f_locals}))
            if write and event == "line" and frame.f_locals.get("size") == 1:
                frame.f_locals["size"] = 40  # what a debugger's "set variable" does
        return hook

    install(hook)
    try:
        events.append(("returned", library.new("md5", "key")))
    finally:
        install(None)
    return events


@pytest.mark.parametrize("tool", ["settrace", "setprofile"])
def test_a_debugger_and_a_profiler_see_the_same_beside_the_watch(library: ModuleType, tool: str) -> None:
    install, before = getattr(sys, tool), (sys.gettrace(), sys.getprofile())
    recorder, seen = Recorder(), {}
    try:
        for watched in (False, True):
            with _watching(watched, MonitoringToolAllocator(), recorder):
                seen[watched] = _events(install, library, write=tool == "settrace")
    finally:
        sys.settrace(before[0])
        sys.setprofile(before[1])
    assert recorder.values == ["md5"]
    assert seen[False][-1] == ("returned", 43 if tool == "settrace" else 4)
    assert len(seen[False]) > 2
    assert seen[True] == seen[False]


def test_a_second_monitoring_tool_sees_the_same_beside_the_watch(library: ModuleType) -> None:
    tools, events = sys.monitoring, sys.monitoring.events
    recorder, code = Recorder(), library.new.__code__
    seen: dict[bool, list[tuple[Any, ...]]] = {False: [], True: []}
    tools.use_tool_id(TOOL_IDS[1], "other")
    try:
        for watched in (False, True):
            for event in (events.PY_START, events.LINE, events.PY_RETURN):
                record = seen[watched]
                tools.register_callback(
                    TOOL_IDS[1], event, lambda *args, event=event, record=record: record.append((event, *args[1:]))
                )
            with _watching(watched, MonitoringToolAllocator(), recorder):
                tools.set_local_events(TOOL_IDS[1], code, events.PY_START | events.LINE | events.PY_RETURN)
                library.new("md5")
            library.new("md5")  # the watch is gone and the other tool is not
        left = tools.get_local_events(TOOL_IDS[1], code)
    finally:
        tools.set_local_events(TOOL_IDS[1], code, 0)
        for event in (events.PY_START, events.LINE, events.PY_RETURN):
            tools.register_callback(TOOL_IDS[1], event, None)
        tools.free_tool_id(TOOL_IDS[1])
    assert recorder.values == ["md5"]
    assert left == events.PY_START | events.LINE | events.PY_RETURN
    assert len(seen[False]) == 10
    assert seen[True] == seen[False]


COVERED = """
import json, sys
sys.path.insert(0, sys.argv[1])
import coverage
from sharpit.engine.sensors.sinks.watch import Argument, Watch, hub

class Watcher:
    context_id, spent, values = "app", False, []
    watches = (Watch("covered", "new", lambda name: name, (Argument("name"),)),)
    def settled(self, *_state): pass
    def seen(self, watch, values, _caller, _request): self.values.append(*values)

lines, watcher = [], Watcher()
for watched in (False, True):
    measured = coverage.Coverage(data_file=None, config_file=False, branch=True, include=[sys.argv[1] + "/*"])
    sys.modules.pop("covered", None)
    measured.start()
    import covered
    if watched:
        hub.enable(watcher)
    covered.new("md5")
    hub.disable(watcher)
    measured.stop()
    data = measured.get_data()
    [name] = data.measured_files()
    lines.append([sorted(data.lines(name)), sorted(data.arcs(name))])
print(json.dumps({"lines": lines, "seen": watcher.values}))
"""


@pytest.mark.parametrize("core", ["sysmon", "ctrace", "pytrace"])
def test_coverage_measures_the_same_beside_the_watch(tmp_path: Path, core: str) -> None:
    (tmp_path / "covered.py").write_text(
        "def new(name):\n    if name == 'md5':\n        name = 'weak'\n    else:\n        name = ''\n    return name\n",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith(("COV_", "COVERAGE_"))}
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", COVERED, str(tmp_path)],
        capture_output=True,
        text=True,
        env={**env, "COVERAGE_CORE": core},
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)
    alone, beside = report["lines"]
    assert report["seen"] == ["md5"]
    assert alone[0] == [1, 2, 3, 6]
    assert beside == alone


def test_threads_that_start_and_stop_the_watch_leave_every_call_of_the_host_intact(library: ModuleType) -> None:
    hub, recorder, wrong = WatchHub(MonitoringToolAllocator()), Recorder(), []
    stop = threading.Event()

    def host() -> None:
        while not stop.is_set():
            if library.new("md5", "key") != 4:
                wrong.append("result")

    callers = [threading.Thread(target=host) for _ in range(3)]
    for caller in callers:
        caller.start()
    try:
        for _ in range(100):
            hub.enable(recorder)
            hub.refresh()
            hub.disable(recorder)
    finally:
        stop.set()
        for caller in callers:
            caller.join(5)
    assert wrong == []
    assert set(recorder.values) <= {"md5"}
    assert [sys.monitoring.get_tool(i) for i in TOOL_IDS] == [None, None]
