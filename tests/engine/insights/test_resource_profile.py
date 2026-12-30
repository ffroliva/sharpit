"""The resource profile: which request a sampled stack belongs to, the one session of the process, and its report.

Every stack here is a real one of a real thread, event loop or AnyIO worker: the internals the sampler reads differ per
Python and AnyIO version, and CI runs this file on each of them.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import gc
import importlib.util
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tracemalloc
import weakref
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FunctionType, SimpleNamespace
from typing import Any

import anyio.to_thread
import pytest

from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights import profile
from sharpit.engine.collectors.insights.profile import ResourceProfile
from sharpit.engine.collectors.insights.resource_profile import attribution, report, sampler
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.resource_profile.sampler import Session, StackSampler
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES

PACKAGE = Path(attribution.__file__).parent
CONTEXT = "ctx"
WAIT = 10.0
KEYS = [
    "state", "reason", "sampler", "startedAt", "endsAt", "finishedAt", "maxDurationSeconds", "cpuSamples",
    "outsideSamples", "requests", "virtualThreadPinningSupported", "pinnedEvents", "outsidePinnedEvents",
    "pinnedDurationMicros", "routes", "routesOmitted", "limitations",
    "baselinePinned", "baselineStartedAt", "baselineFinishedAt", "comparison",
]  # fmt: skip
ROUTE_KEYS = [
    "route", "requests", "cpuSamples", "allocatedBytes", "virtualThreads", "hotFrames", "pinnedEvents",
    "pinnedDurationMicros", "pinnedFrames",
]  # fmt: skip


def _info(request_id: str, context_id: str = CONTEXT) -> RequestInfo:
    return RequestInfo(request_id, context_id, "GET", "/", None, time.perf_counter_ns(), None)


def _named(function: Any, name: str, module: str | None = None) -> Any:
    """``function`` under a name of its own: the independent record of whose work a sampled frame is."""
    code = function.__code__.replace(co_name=name, co_qualname=name)
    scope = function.__globals__ if module is None else {**function.__globals__, "__name__": module}
    return FunctionType(code, scope, name, function.__defaults__, function.__closure__)


def _until(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.001)


class Host:
    """An event loop on a thread of its own, as a server runs it, and work that spins until it is released in turn."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.running: list[str] = []
        self.free: list[bool] = []
        self.thread = threading.Thread(target=self.loop.run_forever, name="host-loop", daemon=True)
        self.thread.start()

    def spinning(self, name: str) -> Any:
        running, free = self.running, self.free

        def spin(*_kept: object) -> None:
            running.append(name)
            turn = len(running)
            while len(free) < turn:
                pass

        return _named(spin, name)

    def submit(self, work: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(work, self.loop)

    def request(self, info: RequestInfo | None, work: Callable[[], Any]) -> Any:
        async def serve() -> None:
            token = REQUEST.set(info)
            try:
                done = work()
                if done is not None:
                    await done
            finally:
                REQUEST.reset(token)

        return self.submit(serve())

    def on_one_worker(self, *served: tuple[str, RequestInfo | None]) -> Any:
        """Sync endpoints one after the other: AnyIO keeps its idle workers per context, so one task runs them all."""

        async def serve() -> None:
            for name, info in served:
                token = REQUEST.set(info)
                await anyio.to_thread.run_sync(self.spinning(name))
                REQUEST.reset(token)

        return self.submit(serve())

    def release(self) -> None:
        self.free.append(True)

    def close(self) -> None:
        self.free.extend([True] * len(self.running))
        self.submit(self.loop.shutdown_default_executor()).result(WAIT)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(WAIT)
        self.loop.close()


@pytest.fixture
def host() -> Iterator[Host]:
    running = Host()
    yield running
    running.close()


def _samples(host: Host | None = None, **options: Any) -> StackSamples:
    return StackSamples(CONTEXT, lambda: None if host is None else host.loop, **options)


def _functions(samples: StackSamples, request_id: str) -> set[str]:
    kept = samples.requests.get(request_id)
    return set() if kept is None else {label[1] for label in kept.frames}


# ---- whose work a stack is -----------------------------------------------------------------------------------------


def test_an_async_endpoint_is_attributed_to_its_request(host: Host) -> None:
    samples = _samples(host)
    spin = host.spinning("work_async")
    done = host.request(_info("r1"), lambda: spin())
    _until(lambda: host.running, "the endpoint runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert _functions(samples, "r1") == {"work_async"}
    assert list(samples.requests) == ["r1"]


def test_a_sync_endpoint_on_an_anyio_worker_is_attributed_to_its_request(host: Host) -> None:
    samples = _samples(host)
    done = host.request(_info("r1"), lambda: anyio.to_thread.run_sync(host.spinning("work_sync")))
    _until(lambda: host.running, "the endpoint runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert _functions(samples, "r1") == {"work_sync"}


def test_a_task_the_request_started_is_attributed_to_the_request(host: Host) -> None:
    samples = _samples(host)
    spin = host.spinning("work_child")

    async def child() -> None:
        spin()

    done = host.request(_info("r1"), lambda: asyncio.create_task(child()))
    _until(lambda: host.running, "the task runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert _functions(samples, "r1") == {"work_child"}


def test_work_without_a_request_counts_as_outside() -> None:
    samples = _samples()
    free: list[bool] = []
    busy = threading.Thread(target=lambda: [None for _ in iter(lambda: bool(free), True)], daemon=True)
    busy.start()
    samples.tick()
    free.append(True)
    busy.join(WAIT)
    assert samples.outside >= 1
    assert samples.outside == samples.samples
    assert samples.requests == {}


@pytest.mark.parametrize("kind", ["raw executor", "plain callback", "another application"])
def test_work_without_evidence_of_this_applications_request_counts_as_outside(host: Host, kind: str) -> None:
    samples = _samples(host)
    if kind == "raw executor":
        host.request(_info("r1"), lambda: asyncio.to_thread(host.spinning("raw")))
    elif kind == "plain callback":
        host.loop.call_soon_threadsafe(host.spinning("callback"))
    else:
        host.request(_info("r2", "another"), lambda: host.spinning("other")())
    _until(lambda: host.running, "the work runs")
    samples.tick()
    host.release()
    assert samples.outside >= 1
    assert samples.requests == {}


# ported: JfrProfilerTests.aThreadThatLeftARequestStopsContributingSamplesToIt
def test_a_thread_that_left_a_request_stops_contributing_samples_to_it(host: Host) -> None:
    samples = _samples(host)
    done = host.on_one_worker(("work", _info("r1")), ("back_in_the_pool", None))
    for turn in (1, 2):
        _until(lambda turn=turn: len(host.running) == turn, f"function {turn} runs")
        samples.tick()
        host.release()
    done.result(WAIT)
    assert _functions(samples, "r1") == {"work"}
    assert samples.outside >= 1


def test_work_left_behind_by_a_request_that_ended_counts_as_outside(host: Host) -> None:
    info = _info("r1")
    info.call_returned = True
    samples = _samples(host)
    done = host.request(info, lambda: host.spinning("left_behind")())
    _until(lambda: host.running, "the work runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert samples.outside >= 1
    assert samples.requests == {}


def test_a_request_that_ends_between_the_two_looks_gets_no_sample(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    info = _info("r1")
    samples = _samples(host)
    done = host.request(info, lambda: host.spinning("still_running")())
    _until(lambda: host.running, "the work runs")
    look, looks = sys._current_frames, [False, True]

    def current_frames() -> dict[int, Any]:
        info.call_returned = looks.pop(0)
        return look()

    monkeypatch.setattr(sys, "_current_frames", current_frames)
    samples.tick()
    monkeypatch.undo()
    host.release()
    done.result(WAIT)
    assert looks == []
    assert samples.outside >= 1
    assert samples.requests == {}


def test_sqlalchemys_greenlets_count_as_outside(host: Host) -> None:
    greenlet = pytest.importorskip("greenlet")
    samples = _samples(host)
    done = host.request(_info("r1"), lambda: greenlet.greenlet(host.spinning("in_a_greenlet")).switch())
    _until(lambda: host.running, "the greenlet runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert samples.outside >= 1
    assert samples.requests == {}


def test_a_worker_that_takes_the_next_request_during_a_reading_is_not_attributed(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stack was the first request's and the context, read a moment later, is the second's."""
    samples = _samples(host)
    done = host.on_one_worker(("first", _info("r1")), ("second", _info("r2")))
    _until(lambda: host.running, "the first request runs")
    read = attribution._worker_context

    def slow(frame: Any) -> object:
        if len(host.running) == 1:
            host.release()
            _until(lambda: len(host.running) == 2, "the second request runs")
        return read(frame)

    monkeypatch.setattr(attribution, "_worker_context", slow)
    samples.tick()
    missed = dict(samples.requests)
    samples.tick()
    host.release()
    done.result(WAIT)
    assert missed == {}
    assert _functions(samples, "r2") == {"second"}


def _burning(name: str, seconds: float = 0.012) -> Any:
    def burn() -> None:
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            pass

    return _named(burn, name)


async def _child(burn: Callable[[], None]) -> None:
    for _ in range(3):
        burn()
        await asyncio.sleep(0)


def test_no_sample_is_attributed_to_another_request(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many short requests at once, each with functions of its own name, and threads that switch in mid-reading."""
    samples = _samples(host)
    before = sys.getswitchinterval()
    stop: list[bool] = []

    async def serve(request_id: str) -> None:
        for part in ("a", "b"):  # one task serves two requests, one after the other
            own = f"{request_id}{part}"
            token = REQUEST.set(_info(own))
            try:
                _burning(f"async_{own}")()
                await asyncio.gather(
                    asyncio.create_task(_child(_burning(f"child_{own}", 0.004))),
                    anyio.to_thread.run_sync(_burning(f"sync_{own}")),
                )
            finally:
                REQUEST.reset(token)

    async def everything() -> None:
        await asyncio.gather(*(serve(f"r{number}") for number in range(12)))

    def outside() -> None:
        count = 0
        while not stop:
            count += 1

    noise = threading.Thread(target=_named(outside, "outside_any"), daemon=True)
    noise.start()
    sys.setswitchinterval(1e-5)
    try:
        done = host.submit(everything())
        while not done.done():
            samples.tick()
    finally:
        sys.setswitchinterval(before)
        stop.append(True)
        noise.join(WAIT)
    done.result(WAIT)
    named = [
        (request_id, *label[1].split("_", 1))
        for request_id, kept in samples.requests.items()
        for label in kept.frames
        if label[1].startswith(("async_", "child_", "sync_", "outside_"))
    ]
    assert [one for one in named if one[2] != one[0]] == []
    assert {kind for _, kind, _ in named} == {"async", "child", "sync"}


# ---- what is no sample ---------------------------------------------------------------------------------------------


def test_threads_that_wait_are_no_samples(host: Host) -> None:
    free = threading.Event()
    jobs: queue.Queue[None] = queue.Queue()
    pool = ThreadPoolExecutor(1)
    pool.submit(int).result(WAIT)
    waiting = [threading.Thread(target=target, daemon=True) for target in (free.wait, jobs.get)]
    for thread in waiting:
        thread.start()
    mine = {*(thread.ident for thread in waiting), host.thread.ident, *(t.ident for t in pool._threads)}
    time.sleep(0.05)
    frames = sys._current_frames()
    shown = {ident: attribution.waits(frame) for ident, frame in frames.items() if ident in mine}
    frames.clear()
    free.set()
    jobs.put(None)
    pool.shutdown()
    assert shown == dict.fromkeys(mine, True)


def test_sharpits_own_threads_are_left_out() -> None:
    from sharpit.engine.daemon_executor import DaemonExecutor

    free: list[bool] = []

    def spin() -> None:
        count = 0
        while not free:
            count += 1

    samples = _samples()
    done = DaemonExecutor(1, "sharpit-test").submit(_named(spin, "own_work"))
    _until(done.running, "the work runs")
    seen: list[attribution.Label | None] = []
    samples.add = lambda _request_id, label: seen.append(label)  # type: ignore[method-assign]
    samples.tick()
    free.append(True)
    done.result(WAIT)
    assert "own_work" not in {label[1] for label in seen if label is not None}


def test_the_thread_that_samples_is_left_out() -> None:
    samples = _samples()
    seen: list[attribution.Label | None] = []
    samples.add = lambda _request_id, label: seen.append(label)  # type: ignore[method-assign]
    samples.tick()
    assert "test_the_thread_that_samples_is_left_out" not in {label[1] for label in seen if label is not None}


# ---- what leaves a stack -------------------------------------------------------------------------------------------


class Canary:
    """An object of the host that can be watched dying."""


@pytest.mark.parametrize("on_a_worker", [False, True])
def test_no_object_of_the_host_outlives_a_reading(host: Host, on_a_worker: bool) -> None:
    samples = _samples(host)
    spin = host.spinning("holder")
    canary = Canary()
    gone = weakref.ref(canary)

    def start(kept: Canary) -> Any:
        if on_a_worker:
            return anyio.to_thread.run_sync(spin, kept)
        return spin(kept)

    gc.collect()
    gc.disable()  # a cycle through a frame would only end with a collection
    try:
        done = host.request(_info("r1"), lambda kept=canary: start(kept))
        del canary
        _until(lambda: host.running, "the endpoint runs")
        samples.tick()
        assert _functions(samples, "r1") == {"holder"}
        host.release()
        done.result(WAIT)
        del done
        host.submit(asyncio.sleep(0.02)).result(WAIT)
        assert gone() is None
    finally:
        gc.enable()


def _leaves(value: object, seen: set[int]) -> Iterator[object]:
    if id(value) in seen:
        return
    seen.add(id(value))
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(key, seen)
            yield from _leaves(item, seen)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _leaves(item, seen)
    elif isinstance(value, attribution.RequestSamples):
        yield from _leaves((value.samples, value.frames), seen)
    else:
        yield value


def test_a_reading_keeps_code_names_only(host: Host) -> None:
    samples = _samples(host)
    spin = host.spinning("holder")
    done = host.request(_info("r1"), lambda: spin("an-argument-of-the-host"))
    _until(lambda: host.running, "the endpoint runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert list(samples.requests) == ["r1"]
    ((module, function, line, file),) = samples.requests["r1"].frames
    assert (module, function, file) == (__name__, "holder", os.path.basename(__file__))
    assert type(line) is int
    leaves = list(_leaves((samples.requests, samples.samples, samples.outside), set()))
    assert {type(leaf) for leaf in leaves} <= {str, int, bool}
    assert "an-argument-of-the-host" not in str(leaves)
    assert "while not free" not in str(leaves)


def test_one_name_is_read_from_the_locals_of_a_frame() -> None:
    reads = [
        path.name
        for path in sorted(PACKAGE.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "f_locals"
    ]
    assert reads == ["attribution.py"]
    assert attribution.WORKER_LOCAL == "context"


def test_a_module_name_that_is_no_text_is_not_kept() -> None:
    free: list[bool] = []

    def spin() -> None:
        count = 0
        while not free:
            count += 1

    odd = FunctionType(spin.__code__, {"__name__": Canary()}, "spin", None, spin.__closure__)
    thread = threading.Thread(target=odd, daemon=True)
    thread.start()
    samples = _samples()
    seen: list[attribution.Label | None] = []
    samples.add = lambda _request_id, label: seen.append(label)  # type: ignore[method-assign]
    samples.tick()
    free.append(True)
    thread.join(WAIT)
    assert any(label is not None and label[0] == "?" for label in seen)


# ---- bounds --------------------------------------------------------------------------------------------------------


def _label(number: int) -> attribution.Label:
    return (f"app.module{number}", f"function{number}", number, f"module{number}.py")


def test_requests_beyond_the_first_ten_thousand_are_not_joined() -> None:
    samples = _samples()
    for number in range(attribution.MAX_REQUESTS + 5):
        samples.add(f"r{number}", None)
    assert attribution.MAX_REQUESTS == 10_000
    assert len(samples.requests) == 10_000
    assert samples.samples == 10_005
    assert samples.outside == 0
    assert samples.requests_truncated is True


def test_a_request_keeps_sixty_four_frames_and_every_sample() -> None:
    samples = _samples()
    for number in range(70):
        samples.add("r1", _label(number))
    samples.add("r1", _label(0))
    assert list(samples.requests) == ["r1"]
    assert len(samples.requests["r1"].frames) == 64
    assert samples.requests["r1"].samples == 71
    assert samples.requests["r1"].frames[_label(0)] == 2


def test_the_memory_of_a_session_of_ten_minutes_with_distinct_frames_is_bounded() -> None:
    samples = _samples()
    tracemalloc.start()
    try:
        for number in range(120_000):  # 12,000 readings of ten busy threads, no frame seen twice
            samples.add(f"r{number % 12_000}", _label(number))
        kept, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert samples.samples == 120_000
    assert sum(len(kept.frames) for kept in samples.requests.values()) == attribution.MAX_FRAMES
    assert samples.frames_truncated is True
    assert kept < 40 * 1024 * 1024


# ---- the session ---------------------------------------------------------------------------------------------------


@pytest.fixture
def own() -> Iterator[StackSampler]:
    made = StackSampler(period=0.001)
    yield made
    made.stop()


def _threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == sampler.THREAD_NAME and t.is_alive()]


def _nothing(_session: Session) -> None:
    return None


def test_a_session_runs_until_it_is_stopped(own: StackSampler) -> None:
    samples = _samples()
    assert own.session().state == "IDLE"
    running = own.start(600, samples, _nothing)
    assert running.state == "RUNNING"
    assert running.owner == CONTEXT
    assert running.ends_at is not None
    assert running.started_at is not None
    assert running.ends_at - running.started_at == 600_000
    assert len(_threads()) == 1
    assert _threads()[0].daemon is True
    done = own.stop()
    assert done.state == "COMPLETED"
    assert done.finished_at is not None
    assert _threads() == []
    assert own.stop() == done  # stopping twice is harmless, as in BootUI


# ported: JfrProfilerTests.aSessionJoinsEachRequestsSamplesToItsSegmentsOnPlatformAndVirtualThreads
def test_a_second_start_joins_the_running_session(own: StackSampler) -> None:
    first = own.start(600, _samples(), _nothing)
    second = own.start(5, StackSamples("another", lambda: None), _nothing)
    assert first.state == "RUNNING"
    assert second == first
    assert len(_threads()) == 1


def test_starts_at_the_same_moment_run_one_session(own: StackSampler) -> None:
    together = threading.Barrier(8)

    def start(_number: int) -> Session:
        together.wait(WAIT)
        return own.start(600, _samples(), _nothing)

    with ThreadPoolExecutor(8) as pool:
        started = list(pool.map(start, range(8)))
    assert {session.state for session in started} == {"RUNNING"}
    assert len(_threads()) == 1


def test_the_session_ends_by_itself_at_its_limit() -> None:
    now = [100.0]
    timed = StackSampler(period=0.001, clock=lambda: now[0])
    ended = threading.Event()
    timed.start(600, _samples(), lambda _session: ended.set())
    assert not ended.wait(0.05)
    now[0] += 600
    assert ended.wait(WAIT)
    _until(lambda: timed.session().state == "COMPLETED", "the session completes")
    _until(lambda: _threads() == [], "the thread ends")


@pytest.mark.parametrize(("used", "read"), [(0.0, True), (0.29, True), (0.31, False)])
def test_the_sampler_waits_while_it_has_used_more_than_its_share(used: float, read: bool) -> None:
    now = iter([100.0])
    timed = StackSampler(period=0.001, clock=lambda: next(now, 110.0), used=lambda: used)  # ten seconds later
    samples, readings = _samples(), threading.Event()
    samples.tick = readings.set  # type: ignore[method-assign]
    timed.start(600, samples, _nothing)
    seen = readings.wait(WAIT if read else 0.2)
    timed.stop()
    assert seen is read


def test_the_session_ends_when_a_reading_raises(own: StackSampler) -> None:
    samples = _samples()

    def broken() -> None:
        raise ValueError("a value of the host")

    samples.tick = broken  # type: ignore[method-assign]
    completed: list[Session] = []
    own.start(600, samples, completed.append)
    _until(lambda: own.session().state == "FAILED", "the session fails")
    _until(lambda: _threads() == [], "the thread ends")
    assert own.session().reason == "The stack sampler stopped: ValueError."
    assert completed == []


def test_a_thread_that_cannot_start_is_a_failed_session(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    refused = own.start(600, _samples(), _nothing)
    assert refused.state == "FAILED"
    assert refused.reason == "The stack sampler could not start: RuntimeError."


def test_another_application_does_not_end_the_session(own: StackSampler) -> None:
    own.start(600, _samples(), _nothing)
    assert own.stop("another").state == "RUNNING"
    assert own.stop(CONTEXT).state == "COMPLETED"


# ported: JfrProfilerTests.withoutASessionASegmentCreatesNoEvent
def test_no_frame_is_read_and_no_thread_runs_without_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    original = sys._current_frames
    monkeypatch.setattr(sys, "_current_frames", lambda: (reads.append(1), original())[1])
    before = set(threading.enumerate())
    made = StackSampler(period=0.001)
    service = _service(made)
    service.status()
    service.stop()
    time.sleep(0.02)
    assert reads == []
    assert set(threading.enumerate()) - before == set()
    service.start()
    _until(lambda: reads, "a session reads the stacks")  # the spy sees the sampler: the silence above means something
    service.stop()
    reads.clear()
    time.sleep(0.02)
    assert reads == []


AT_EXIT = """
import atexit, threading
def last():
    from sharpit.engine.collectors.insights.resource_profile import sampler
    alive = [t for t in threading.enumerate() if t.name == sampler.THREAD_NAME]
    print(sampler.SHARED.session().state, len(alive))
atexit.register(last)  # registered first, so called last
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.resource_profile.sampler import SHARED
print(SHARED.start(600, StackSamples("ctx", lambda: None), lambda session: None).state)
"""


def test_the_session_ends_with_the_interpreter() -> None:
    done = subprocess.run([sys.executable, "-c", AT_EXIT], capture_output=True, text=True, timeout=30, check=False)
    assert (done.stdout.split(), done.returncode) == (["RUNNING", "COMPLETED", "0"], 0), done.stderr


def test_a_forked_child_has_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook itself, on every platform: another thread can hold the lock at the moment of the fork."""
    registered: list[dict[str, Callable[[], None]]] = []
    monkeypatch.setattr(os, "register_at_fork", lambda **hooks: registered.append(hooks), raising=False)
    spec = importlib.util.spec_from_file_location("sampler_with_fork", sampler.__file__)
    assert spec is not None
    assert spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "sampler_with_fork", fresh)
    spec.loader.exec_module(fresh)
    assert [list(hooks) for hooks in registered] == [["after_in_child"]]
    fresh.SHARED.start(600, _samples(), _nothing)
    (thread,) = _threads()
    run = fresh.SHARED._run
    fresh.SHARED._lock.acquire()
    registered[0]["after_in_child"]()
    assert fresh.SHARED.session().state == "IDLE"
    run.stopped.set()  # no fork here: the parent's thread is still this process's
    run.thread.join(0.05)
    fresh.SHARED.stop()
    assert thread.name == sampler.THREAD_NAME


FORKED = """
import os, threading, time
from sharpit.engine.collectors.insights.resource_profile import sampler
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
sampler.SHARED.start(600, StackSamples("ctx", lambda: None), lambda session: None)
child = os.fork()
if child == 0:
    import signal
    signal.alarm(10)
    alive = [t for t in threading.enumerate() if t.name == sampler.THREAD_NAME]
    idle = sampler.SHARED.session().state == "IDLE" and sampler.SHARED.stop().state == "IDLE"
    os._exit(0 if idle and not alive else 1)
code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
print(code, sampler.SHARED.session().state)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork on Windows")
def test_a_forked_child_runs_no_session_and_its_parent_keeps_its_own() -> None:
    done = subprocess.run([sys.executable, "-c", FORKED], capture_output=True, text=True, timeout=30, check=False)
    assert done.stdout.split() == ["0", "RUNNING"], done.stderr


@pytest.mark.parametrize("missing", ["free-threaded", "no-frames"])
def test_a_python_whose_stacks_cannot_be_read_is_unavailable(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    if missing == "free-threaded":
        monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    else:
        monkeypatch.delattr(sys, "_current_frames")
    service = _service(StackSampler(period=0.001))
    refused = service.start()
    assert refused["state"] == "UNAVAILABLE"
    assert (
        refused["reason"]
        == {
            "free-threaded": "Stack samples are not read on a free-threaded Python build.",
            "no-frames": "This Python has no sys._current_frames, which the stack sampler reads.",
        }[missing]
    )
    assert _threads() == []


# ---- the report ----------------------------------------------------------------------------------------------------


def _service(own_sampler: StackSampler, **options: Any) -> ResourceProfile:
    journal = options.pop("journal", None) or RuntimeJournal(sources=JOURNAL_SOURCES)
    masker = Masker(options.pop("exposure", Exposure.MASKED), True)
    return ResourceProfile(journal, 60, context_id=CONTEXT, masker=masker, sampler=own_sampler, **options)


def _sampled(own_sampler: StackSampler, request_id: str) -> int:
    run = own_sampler._run
    kept = None if run is None else run.samples.requests.get(request_id)
    return 0 if kept is None else kept.samples


def _record(service: ResourceProfile, request_id: str, route: str) -> None:
    service.journal.offer({"source": "http", "requestId": request_id, "route": route, "method": "GET", "status": 200})


def _finished(service: ResourceProfile, monkeypatch: pytest.MonkeyPatch, fill: Callable[[StackSamples], None]) -> Any:
    """A session whose readings are ``fill``'s."""
    filled = threading.Event()

    def tick(samples: StackSamples) -> None:
        if not filled.is_set():
            fill(samples)
            filled.set()

    monkeypatch.setattr(StackSamples, "tick", tick)
    assert service.start()["state"] == "RUNNING"
    assert filled.wait(WAIT)
    return service.stop()


# ported: ResourceProfileServiceTests.aSessionReportsItsSamplesByTheRouteTheJournalNamesForEachRequest
def test_a_session_reports_its_samples_by_the_route_the_journal_names_for_each_request(
    host: Host, own: StackSampler
) -> None:
    shown = {"http-exchanges": True}
    service = _service(own, loop=lambda: host.loop, panel_enabled=lambda panel: shown.get(panel, True))
    assert service.status()["state"] == "IDLE"
    running = service.start()
    assert list(running) == KEYS
    assert running["state"] == "RUNNING"
    assert running["maxDurationSeconds"] == 60
    assert running["endsAt"] - running["startedAt"] == 60_000
    for request_id in ("recorded", "evicted"):
        done = host.request(_info(request_id), lambda name=request_id: host.spinning(name)())
        _until(lambda name=request_id: _sampled(own, name) > 2, f"{request_id} is sampled")
        host.release()
        done.result(WAIT)
    _record(service, "recorded", "GET /api/report/{id}")
    done = service.stop()

    assert done["state"] == "COMPLETED"
    assert done["requests"] == 2
    assert done["cpuSamples"] > 0
    assert {row["route"] for row in done["routes"]} == {"GET /api/report/{id}", report.NOT_RETAINED}
    row = next(row for row in done["routes"] if row["route"] == "GET /api/report/{id}")
    assert list(row) == ROUTE_KEYS
    assert row["requests"] == 1
    assert row["cpuSamples"] > 0
    assert 0 < len(row["hotFrames"]) <= 5
    assert row["hotFrames"][0]["frame"].startswith(f"{__name__}.recorded (test_resource_profile.py:")
    assert any("not as a measured time" in limitation for limitation in done["limitations"])
    assert service.status() == done  # the results stay until the next session
    kept = copy.deepcopy(done)
    changed = service.status()
    changed["limitations"].append("a note of the reader")
    changed["routes"][0]["hotFrames"][0]["samples"] = -1
    assert service.status() == kept

    shown["http-exchanges"] = False
    hidden = service.status()
    assert hidden["routes"] == []
    assert hidden["routesOmitted"] == 0
    assert hidden["cpuSamples"] == done["cpuSamples"]
    assert report.ROUTES_HIDDEN in hidden["limitations"]
    shown["http-exchanges"] = True
    assert service.status()["routes"] == done["routes"]


# ported: ResourceProfileServiceTests.withoutTheResourcesSourceOrTheJournalNoSessionStarts
def test_without_the_resources_source_or_the_journal_no_session_starts(own: StackSampler) -> None:
    refused = _service(own, journal=RuntimeJournal(sources=("http", "sql"))).start()
    assert refused["state"] == "UNAVAILABLE"
    assert refused["reason"] == profile.RESOURCES_OFF
    disabled = ResourceProfile(None, 5, sampler=own).start()
    assert disabled["state"] == "UNAVAILABLE"
    assert disabled["reason"] == profile.DISABLED
    assert _threads() == []


def test_what_python_does_not_measure_is_null_and_never_zero(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    reports = [service.status(), ResourceProfile(None, 5, sampler=own).status()]
    reports.append(_finished(service, monkeypatch, lambda samples: samples.add("r1", _label(1))))
    assert [r["state"] for r in reports] == ["IDLE", "UNAVAILABLE", "COMPLETED"]
    for shown in reports:
        assert list(shown) == KEYS
        assert shown["virtualThreadPinningSupported"] is False
        assert [shown[key] for key in ("pinnedEvents", "outsidePinnedEvents", "pinnedDurationMicros")] == [None] * 3
        assert shown["baselinePinned"] is False
        assert [shown[key] for key in ("baselineStartedAt", "baselineFinishedAt", "comparison")] == [None] * 3
    (row,) = reports[-1]["routes"]
    assert [row[key] for key in ("allocatedBytes", "pinnedEvents", "pinnedDurationMicros")] == [None] * 3
    assert (row["virtualThreads"], row["pinnedFrames"]) == (False, [])


def test_the_texts_say_samples_of_threads_that_were_not_waiting(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = _finished(_service(own), monkeypatch, lambda samples: samples.add(None, None))
    texts = " ".join(done["limitations"])
    assert "samples of threads that were not waiting" in texts
    assert "C extension" in texts
    assert "cpu time" not in json.dumps(done).lower()


def test_the_report_lists_twenty_routes_and_five_frames_and_keeps_the_rest(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)

    def fill(samples: StackSamples) -> None:
        for number in range(25):
            _record(service, f"r{number}", f"GET /route{number:02}")
            for _ in range(number + 1):
                samples.add(f"r{number}", _label(number))
        for frame in range(8):
            samples.add("r24", _label(100 + frame))

    done = _finished(service, monkeypatch, fill)
    assert [row["route"] for row in done["routes"][:2]] == ["GET /route24", "GET /route23"]
    assert len(done["routes"]) == 20
    assert done["routesOmitted"] == 5
    assert done["routes"][0]["hotFrames"][0] == {"frame": "app.module24.function24 (module24.py:24)", "samples": 25}
    assert len(done["routes"][0]["hotFrames"]) == 5
    assert service.latest is not None
    assert len(service.latest["routes"]) == 25
    assert len(service.latest["routes"][0]["hotFrames"]) == 9


def test_the_two_finished_reports_are_kept_for_a_comparison(own: StackSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine.collectors.insights.resource_profile.comparison import compare_profiles

    service = _service(own)
    first = _finished(service, monkeypatch, lambda samples: samples.add(None, None))
    assert service.baseline is None
    second = _finished(service, monkeypatch, lambda samples: [samples.add(None, None) for _ in range(3)])
    assert service.baseline is not None
    assert service.latest is not None
    assert (service.baseline["cpuSamples"], service.latest["cpuSamples"]) == (1, 3)
    compared = compare_profiles(service.latest, service.baseline)
    assert compared is not None
    assert compared["deltaCpuSamples"] == 2
    assert (first["comparison"], second["comparison"]) == (None, compared)


def test_metadata_only_exposure_hides_the_frames_and_reads_none(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own, exposure=Exposure.METADATA_ONLY)
    _record(service, "r1", "GET /a")
    done = _finished(service, monkeypatch, lambda samples: samples.add("r1", _label(1) if samples._frames else None))
    (row,) = done["routes"]
    assert (row["route"], row["cpuSamples"], row["hotFrames"]) == ("GET /a", 1, [])
    assert report.FRAMES_HIDDEN in done["limitations"]


def test_under_metadata_only_exposure_no_name_of_a_frame_is_kept(host: Host) -> None:
    samples = _samples(host, frames=False)
    done = host.request(_info("r1"), lambda: host.spinning("work")())
    _until(lambda: host.running, "the endpoint runs")
    samples.tick()
    host.release()
    done.result(WAIT)
    assert {name: (kept.samples, kept.frames) for name, kept in samples.requests.items()} == {"r1": (1, {})}


def test_a_secret_in_a_name_is_masked_and_an_ordinary_name_is_not(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    service = _service(own)

    def fill(samples: StackSamples) -> None:
        samples.add("r1", (f"tenants.{key}", key, 7, f"{key}.py"))
        samples.add("r1", ("app.auth_token", "reset_password", 12, "auth_token.py"))

    frames = [frame["frame"] for frame in _finished(service, monkeypatch, fill)["routes"][0]["hotFrames"]]
    assert key not in str(frames)
    assert "app.auth_token.reset_password (auth_token.py:12)" in frames


def test_requests_that_sampling_left_out_and_cut_reports_say_so(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fill(samples: StackSamples) -> None:
        samples.requests_truncated = samples.frames_truncated = True

    service = _service(own)
    service.journal.sampler = SimpleNamespace(unsampled=1)
    limitations = _finished(service, monkeypatch, fill)["limitations"]
    assert "Samples of requests beyond the first 10,000 were not joined." in limitations
    assert "Frames beyond the first 50,000 of the session were not kept." in limitations
    assert report.NOT_SELECTED in limitations


def test_a_failed_session_says_why_and_keeps_the_last_report(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    _finished(service, monkeypatch, lambda samples: samples.add(None, None))

    def broken(_samples: StackSamples) -> None:
        raise ValueError("a value of the host")

    monkeypatch.setattr(StackSamples, "tick", broken)
    service.start()
    _until(lambda: service.status()["state"] == "FAILED", "the session fails")
    assert service.status()["reason"] == "The stack sampler stopped: ValueError."
    assert service.latest is not None
    assert service.latest["cpuSamples"] == 1


def test_another_application_sees_the_running_session_and_not_its_report(
    own: StackSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(own)
    other = ResourceProfile(service.journal, 60, context_id="another", sampler=own)
    monkeypatch.setattr(StackSamples, "tick", lambda _samples: None)
    service.start()
    assert other.start()["state"] == "RUNNING"
    service.stop()
    assert service.status()["state"] == "COMPLETED"
    assert other.status()["state"] == "IDLE"
