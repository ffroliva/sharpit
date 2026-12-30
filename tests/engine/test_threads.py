"""Threads and asyncio tasks (F9, spec §7.9): inferred thread states, await-chain task stacks, the loop hand-off.

Derived cases: BootUI's ``ThreadDumpService`` reads JVM thread states; CPython has none, so sharpit infers them.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tests.golden import assert_parity

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.streams import SSE_TASK
from sharpit.engine.collectors.health import health_service
from sharpit.engine.collectors.pools import pools_report
from sharpit.engine.collectors.threads import (
    BLOCKING_WAITS,
    FREE_THREADED,
    MAX_TASKS,
    NO_LOOP,
    REPORT_KEYS,
    TASK_KEYS,
    THREAD_KEYS,
    infer_state,
    task_info,
    task_stack,
    threads_report,
)
from sharpit.engine.tools import CallContext, call_tool
from sharpit.fastapi.adapter import SharpitHandle

_HANDLES: list[SharpitHandle] = []
SECRET = "hunter2-local-value"


@pytest.fixture(autouse=True)
def _uninstall() -> Iterator[None]:
    yield
    while _HANDLES:
        _HANDLES.pop().uninstall_capture()


def _ctx(**options: Any) -> Any:
    handle = install(FastAPI(), enabled="ON", show_banner=False, mcp_enabled="ON", **options)
    _HANDLES.append(handle)
    return handle.context


class LoopThread:
    """An event loop running in its own thread, like uvicorn's, so the test thread is an off-loop reader."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="test-loop", daemon=True)
        self.thread.start()

    def run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(5)

    def spawn(self, factory: Callable[[], Coroutine[Any, Any, Any]], name: str, **kw: Any) -> asyncio.Task[Any]:
        async def make() -> asyncio.Task[Any]:
            return asyncio.get_running_loop().create_task(factory(), name=name, **kw)

        return self.run(make())

    def close(self) -> None:
        async def cancel_all() -> None:
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        self.run(cancel_all())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def loop_thread() -> Iterator[LoopThread]:
    lt = LoopThread()
    yield lt
    lt.close()


async def _forever() -> None:
    await asyncio.sleep(60)


def _names(report: dict[str, Any]) -> list[str]:
    return [t["name"] for t in report["tasks"]]


# --- thread states --------------------------------------------------------------------------------------------------


def _fake_frame(module: str, qualname: str) -> Any:
    return SimpleNamespace(
        f_globals={"__name__": module}, f_code=SimpleNamespace(co_qualname=qualname, co_filename=f"{module}.py")
    )


@pytest.mark.parametrize(("module", "qualname"), sorted(BLOCKING_WAITS))
def test_infer_state_table(module: str, qualname: str):
    assert infer_state([_fake_frame(module, qualname), _fake_frame("app", "work")]) == "WAITING"
    assert infer_state([_fake_frame("app", "work"), _fake_frame(module, qualname)]) == "RUNNABLE"  # innermost only


def test_infer_state_runnable_cases():
    assert infer_state([]) == "RUNNABLE"
    assert infer_state([_fake_frame("threading", "Thread.run")]) == "RUNNABLE"


@pytest.mark.parametrize("wait", ["event", "queue", "executor"])
def test_real_blocked_threads_waiting(wait: str):
    import queue
    from concurrent.futures import ThreadPoolExecutor

    event, q = threading.Event(), queue.Queue[int]()
    executor = ThreadPoolExecutor(1, thread_name_prefix="t8-idle")
    target: dict[str, Callable[[], object]] = {"event": lambda: event.wait(5), "queue": lambda: q.get(timeout=5)}
    if wait == "executor":
        executor.submit(lambda: None).result(5)
        name = next(t.name for t in threading.enumerate() if t.name.startswith("t8-idle"))
    else:
        name = f"t8-{wait}"
        threading.Thread(target=target[wait], name=name, daemon=True).start()
    try:
        deadline = time.monotonic() + 5
        while True:
            row = next(r for r in threads_report(_ctx(), name, None, None, None)["threads"] if r["name"] == name)
            if row["state"] == "WAITING" or time.monotonic() > deadline:
                break
            time.sleep(0.01)
        assert row["state"] == "WAITING", row["stackTrace"][:3]
    finally:
        event.set()
        q.put(1)
        executor.shutdown(wait=True)


def test_state_exact_filter():
    event = threading.Event()
    threading.Thread(target=event.wait, args=(5,), name="t8-filter", daemon=True).start()
    ctx = _ctx()
    try:
        time.sleep(0.05)
        waiting = threads_report(ctx, None, "waiting", None, None)
        assert "t8-filter" in [r["name"] for r in waiting["threads"]]
        assert {r["state"] for r in waiting["threads"]} == {"WAITING"}
        assert threads_report(ctx, None, "WAIT", None, None)["threads"] == []  # exact, not a substring
        named = threads_report(ctx, "T8-FILTER", None, None, None)
        assert [r["name"] for r in named["threads"]] == ["t8-filter"]
        assert named["page"]["total"] == threading.active_count()
        counts = {c["state"]: c["count"] for c in named["stateCounts"]}
        assert sum(counts.values()) == named["totalThreads"]
    finally:
        event.set()


# --- task stacks ----------------------------------------------------------------------------------------------------


async def _inner() -> None:
    await asyncio.sleep(60)


async def _middle() -> None:
    await _inner()


async def _outer() -> None:
    await _middle()


def _functions(stack: list[str]) -> list[str]:
    return [s.split(" (", 1)[0].rsplit(".", 1)[-1] for s in stack]


def test_task_stuck_in_nested_sleep_full_stack(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delattr(asyncio, "capture_call_graph", raising=False)  # the await-chain walk (Python < 3.14)
    task = loop_thread.spawn(_outer, "nested")
    loop_thread.run(asyncio.sleep(0.01))
    stack = task_stack(task, 64)
    assert _functions(stack) == ["sleep", "_inner", "_middle", "_outer"]
    assert stack[1].startswith("test_threads._inner (test_threads.py:")
    assert _functions(task_stack(task, 2)) == ["sleep", "_inner"]  # the innermost frames are kept


def test_task_stack_capture_call_graph_branch(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch):
    task = loop_thread.spawn(_outer, "graph")
    loop_thread.run(asyncio.sleep(0.01))
    frames = [_fake_frame("app", name) for name in ("inner", "middle", "outer")]  # innermost first, as 3.14 gives
    for line, frame in enumerate(frames, 1):
        frame.f_lineno = line
    seen: list[object] = []

    def fake_graph(future: object) -> Any:
        seen.append(future)
        return SimpleNamespace(call_stack=tuple(SimpleNamespace(frame=f) for f in frames))

    monkeypatch.setattr(asyncio, "capture_call_graph", fake_graph, raising=False)
    assert _functions(task_stack(task, 64)) == ["inner", "middle", "outer"]  # order kept, not reversed
    assert _functions(task_stack(task, 2)) == ["inner", "middle"]  # the innermost frames are kept
    assert seen == [task, task]


def test_cancelled_task_state_and_none_coro():
    ctx = _ctx()

    class FutureWithTaskMetadata(asyncio.Future[None]):
        def get_name(self) -> str:
            return "fake"

        def get_coro(self) -> None:
            return None

        def get_context(self) -> contextvars.Context:
            return contextvars.copy_context()

    async def check() -> None:
        loop = asyncio.get_running_loop()
        cancelled, done, pending = (FutureWithTaskMetadata(loop=loop) for _ in range(3))
        cancelled.cancel()
        done.set_result(None)
        assert task_info(ctx, cancelled, 8, names_only=False)["state"] == "CANCELLED"  # cancelled before done()
        assert task_info(ctx, done, 8, names_only=False)["state"] == "DONE"
        row = task_info(ctx, pending, 8, names_only=False)
        assert (row["state"], row["coroutine"], row["stackTrace"], row["request"]) == ("PENDING", None, [], None)

    asyncio.run(check())


# --- the loop hand-off ----------------------------------------------------------------------------------------------


def test_off_loop_reader_collects_on_loop(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, "t8-sleeper")
    report = threads_report(ctx, None, None, None, None)  # from the test thread, not the loop thread
    (row,) = [t for t in report["tasks"] if t["name"] == "t8-sleeper"]
    assert (row["coroutine"], row["state"], row["request"]) == ("_forever", "PENDING", None)
    assert _functions(row["stackTrace"])[-1] == "_forever"
    assert report["taskCount"] == len(report["tasks"])
    assert report["warnings"] == []


def test_on_loop_reader_skips_itself():
    ctx = _ctx()

    async def main() -> dict[str, Any]:
        ctx.capture.loop = asyncio.get_running_loop()
        asyncio.get_running_loop().create_task(_forever(), name="t8-on-loop")
        await asyncio.sleep(0)
        return threads_report(ctx, None, None, None, None)

    report = asyncio.run(main())
    assert _names(report) == ["t8-on-loop"]  # the reading task itself is not listed


def test_no_loop_warning():
    ctx = _ctx()
    report = threads_report(ctx, None, None, None, None)
    assert (report["tasks"], report["taskCount"], report["warnings"]) == ([], 0, [NO_LOOP])
    closed = asyncio.new_event_loop()
    closed.close()
    ctx.capture.loop = closed  # a TestClient without `with` leaves a closed loop behind
    assert threads_report(ctx, None, None, None, None)["warnings"] == [NO_LOOP]


def test_sse_tasks_excluded(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    sse = contextvars.copy_context()
    sse.run(SSE_TASK.set, True)
    loop_thread.spawn(_forever, "t8-sse", context=sse)
    loop_thread.spawn(_forever, "t8-plain")
    assert _names(threads_report(ctx, None, None, None, None)) == ["t8-plain"]


def test_task_request_link(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    info = RequestInfo("r1", ctx.context_id, "GET", "/owners/1", None, time.perf_counter_ns() - 5_000_000, None)
    request_ctx = contextvars.copy_context()
    request_ctx.run(REQUEST.set, info)
    loop_thread.spawn(_forever, "t8-request", context=request_ctx)
    (row,) = threads_report(ctx, None, None, None, None)["tasks"]
    assert (row["request"]["method"], row["request"]["path"]) == ("GET", "/owners/1")
    assert row["request"]["ageMs"] >= 5
    assert tuple(row["request"]) == ("method", "path", "ageMs")


def test_free_threaded_names_only(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, "t8-free")
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    report = threads_report(ctx, None, None, None, None)
    assert report["warnings"] == [FREE_THREADED]
    assert all(r["stackTrace"] == [] and r["state"] == "UNKNOWN" for r in report["threads"])
    (row,) = report["tasks"]
    assert (row["name"], row["coroutine"], row["stackTrace"], row["request"]) == ("t8-free", None, [], None)


def test_metadata_only_hides_stacks(loop_thread: LoopThread):
    ctx = _ctx(expose_values="METADATA_ONLY")
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, "t8-meta")
    event = threading.Event()
    threading.Thread(target=event.wait, args=(5,), name="t8-meta-wait", daemon=True).start()
    try:
        time.sleep(0.05)
        report = threads_report(ctx, None, None, None, None)
        assert all(r["stackTrace"] == [] for r in report["threads"] + report["tasks"])
        assert _names(report) == ["t8-meta"]
        (row,) = [r for r in report["threads"] if r["name"] == "t8-meta-wait"]
        assert row["state"] == "WAITING"  # the state is metadata: only the stack text is hidden
        assert [r["name"] for r in threads_report(ctx, None, "WAITING", None, None)["threads"]].count("t8-meta-wait")
    finally:
        event.set()


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0aHJlYWRzIn0.c2lnbmF0dXJlLWJ5dGVz"


@pytest.mark.parametrize("free_threaded", [False, True])
def test_task_names_masked(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch, free_threaded: bool):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, JWT)
    if free_threaded:
        monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    report = threads_report(ctx, None, None, None, None)
    assert len(report["tasks"]) == 1
    assert JWT not in json.dumps(report)


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL"])
def test_tasks_sorted_by_shown_name(loop_thread: LoopThread, exposure: str):
    ctx = _ctx(expose_values=exposure)
    ctx.capture.loop = loop_thread.loop
    for name in ("z-last", "worker a", f"worker {JWT}", JWT, "a-first"):
        loop_thread.spawn(_forever, name)
    report = threads_report(ctx, None, None, None, None)
    expected = (
        ["a-first", JWT, "worker a", f"worker {JWT}", "z-last"]
        if exposure == "FULL"
        else ["******", "a-first", "worker ******", "worker a", "z-last"]
    )
    assert _names(report) == expected


@pytest.mark.parametrize("exposure", ["MASKED", "FULL"])
def test_task_cap_uses_shown_name_order(loop_thread: LoopThread, exposure: str):
    ctx = _ctx(expose_values=exposure)
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, "a-first")
    loop_thread.spawn(_forever, JWT)
    report = threads_report(ctx, None, None, None, 1)
    assert _names(report) == (["a-first"] if exposure == "FULL" else ["******"])


def test_tasks_with_colliding_masked_names_sort_without_error(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    for name in ("a-first", JWT, aws_key):
        loop_thread.spawn(_forever, name)
    report = threads_report(ctx, None, None, None, None)
    assert _names(report) == ["******", "******", "a-first"]
    assert JWT not in json.dumps(report)
    assert aws_key not in json.dumps(report)


def test_task_names_beyond_the_cap_are_not_masked_on_the_loop(loop_thread: LoopThread, monkeypatch: pytest.MonkeyPatch):
    """Masking runs on the host's event loop, so its work must not grow with the number of the host's tasks."""
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    masked: list[str] = []
    mask_name = ctx.masker.mask_name

    def counted(name: str) -> str:
        masked.append(name)
        return mask_name(name)

    monkeypatch.setattr(ctx.masker, "mask_name", counted)
    for n in range(MAX_TASKS + 10):
        loop_thread.spawn(_forever, f"job-{n:04}")
    report = threads_report(ctx, None, None, None, 5)
    assert _names(report) == [f"job-{n:04}" for n in range(5)]
    assert len([name for name in masked if name.startswith("job-")]) == MAX_TASKS


def test_task_cap_follows_clamped_limit(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    for n in range(5):
        loop_thread.spawn(_forever, f"t8-lim-{n}")
    for limit in (-3, 0, 1):  # paged clamps the thread page to 1 row; the task list follows it
        report = threads_report(ctx, None, None, None, limit)
        assert (len(report["threads"]), _names(report)) == (1, ["t8-lim-0"]), limit


def test_tasks_capped_500(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    for n in range(MAX_TASKS + 10):
        loop_thread.spawn(_forever, f"t8-{n:04d}")
    report = threads_report(ctx, None, None, None, None)
    assert (len(report["tasks"]), report["taskCount"]) == (MAX_TASKS, MAX_TASKS + 10)


def test_mcp_limit_caps_tasks(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    for n in range(5):
        loop_thread.spawn(_forever, f"t8-mcp-{n}")
    report = call_tool(CallContext(ctx, {}), "get_threads", {"limit": 2}, via="mcp")
    assert (len(report["tasks"]), report["taskCount"], len(report["threads"])) == (2, 5, 2)


def test_no_locals_or_args(loop_thread: LoopThread):
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop

    async def holder(argument: str) -> None:
        local = argument + "-local"  # noqa: F841 - a local value the report must never carry
        await asyncio.sleep(60)

    loop_thread.spawn(lambda: holder(SECRET), "t8-locals")
    event = threading.Event()

    def blocked(argument: str) -> None:
        event.wait(5)

    threading.Thread(target=blocked, args=(SECRET,), name="t8-locals-thread", daemon=True).start()
    try:
        assert SECRET not in json.dumps(threads_report(ctx, None, None, None, None))
    finally:
        event.set()


def test_shape_keys_match_bootui(loop_thread: LoopThread):
    # ported: ThreadDumpReport, ThreadInfoDto, ThreadStateCountDto, PageMetadata
    # (tasks, taskCount and warnings are sharpit additions, spec §17)
    assert REPORT_KEYS == (
        "available", "unavailableReason", "capturedAt", "totalThreads", "daemonThreads", "peakThreads",
        "startedThreadCount", "virtualThreadsSupported", "cpuTimeSupported", "deadlockDetected", "deadlockedThreadIds",
        "stateCounts", "threads", "page", "tasks", "taskCount", "warnings",
    )  # fmt: skip
    assert THREAD_KEYS == (
        "id", "name", "state", "priority", "daemon", "virtual", "cpuTimeMillis", "userTimeMillis", "blockedCount",
        "waitedCount", "inNative", "suspended", "deadlocked", "lockName", "lockOwnerId", "lockOwnerName", "stackTrace",
    )  # fmt: skip
    assert TASK_KEYS == ("name", "coroutine", "state", "stackTrace", "request")
    ctx = _ctx()
    ctx.capture.loop = loop_thread.loop
    loop_thread.spawn(_forever, "t8-shape")
    report = threads_report(ctx, None, None, None, None)
    assert tuple(report) == REPORT_KEYS
    assert tuple(report["threads"][0]) == THREAD_KEYS
    assert tuple(report["tasks"][0]) == TASK_KEYS
    assert tuple(report["stateCounts"][0]) == ("state", "count")
    assert tuple(report["page"]) == ("total", "matched", "offset", "limit", "returned", "hasMore")


def test_d3_panels_2_2_0_golden_conformance(tmp_path: Any, no_side_effects: SideEffectGuard):
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'parity.db'}", poolclass=sa.QueuePool)
    ctx = _ctx(state_dir=str(no_side_effects.state_dir))
    pools_ctx = _ctx(state_dir=str(no_side_effects.state_dir), engines=[engine])
    no_side_effects.rebaseline()

    assert_parity("database-connection-pools", "pools", pools_report(pools_ctx))
    assert_parity("health", "health", health_service(ctx).report())

    current_thread_id = threading.get_ident()
    report = threads_report(ctx, None, None, None, None)
    assert_parity("threads", "captured", report)
    row = next(thread for thread in report["threads"] if thread["id"] == current_thread_id)
    assert row["cpuTimeMillis"] is not None


def test_threads_report_emits_user_time_when_resource_supports_it(monkeypatch: pytest.MonkeyPatch):
    import sys

    usage = SimpleNamespace(RUSAGE_THREAD=7, getrusage=lambda who: SimpleNamespace(ru_utime=1.25))
    monkeypatch.setitem(sys.modules, "resource", usage)
    report = threads_report(_ctx(), None, None, None, None)
    row = next(thread for thread in report["threads"] if thread["id"] == threading.get_ident())
    assert row["userTimeMillis"] == 1250


def test_threads_report_has_no_cpu_time_when_the_platform_has_no_thread_clock(monkeypatch: pytest.MonkeyPatch):
    def no_thread_clock() -> float:
        raise NotImplementedError

    monkeypatch.setattr("time.thread_time", no_thread_clock)
    report = threads_report(_ctx(), None, None, None, None)
    row = next(thread for thread in report["threads"] if thread["id"] == threading.get_ident())
    assert row["cpuTimeMillis"] is None
    assert report["cpuTimeSupported"] is False


def test_threads_report_has_no_user_time_when_resource_has_no_per_thread_usage(monkeypatch: pytest.MonkeyPatch):
    import sys

    usage = SimpleNamespace(getrusage=lambda who: SimpleNamespace(ru_utime=1.25))  # no RUSAGE_THREAD, as on macOS
    monkeypatch.setitem(sys.modules, "resource", usage)
    report = threads_report(_ctx(), None, None, None, None)
    row = next(thread for thread in report["threads"] if thread["id"] == threading.get_ident())
    assert row["userTimeMillis"] is None
