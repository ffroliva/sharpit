"""Measure the cost, attribution accuracy, idle recognition, and churn safety of a Python stack sampler.

Runs four measurements with a minimal daemon-thread sampler built on ``sys._current_frames()``:

1. Paired throughput (sampler off vs on at configurable periods, default 10, 20, and 50 ms, interleaved
   with an A/A control using ABBA/BAAB sandwiches and 95 % bootstrap confidence intervals) for an async
   FastAPI endpoint, a sync FastAPI endpoint, and 40 busy threads.
2. Request attribution against an independent function-name ground truth (right, wrong, unknown counts),
   listing every internal name read, testing ``uvloop`` on Linux, and printing exact commands for other
   Python, AnyIO, and Starlette versions.
3. Waiting-vs-working frame classification on ``select``, ``epoll``, ``Queue.get``, ``Condition.wait``,
   and a working control.
4. Sustained thread churn (60 s by default) tracking sampler errors and memory retained through frames.

Usage: ``python scripts/dev/profile_stack_sampler.py [--quick] [--step all|throughput|attribution|idle|churn]
[--period-ms MS ...] [--rounds N]``
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import gc
import hashlib
import importlib.metadata
import math
import platform
import queue
import random
import selectors
import socket
import statistics
import sys
import threading
import time
import tracemalloc
import types
import weakref
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, cast

from starlette.responses import PlainTextResponse
from starlette.types import Message

import fastapi
import sharpit
from sharpit import install
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.fastapi.adapter import SharpitHandle
from sharpit.fastapi.capture import CaptureMiddleware

SAMPLE_PERIODS_MS: tuple[int, ...] = (10, 20, 50)
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261228
MIN_TICKS_PER_WAVE = 20
WAVE_TICK_HEADROOM = 1.40
MIN_WAVE_SECONDS = 1.0
PLANTED_EXTRA_WORK_PCT = 5.0
MAX_REQUESTS = 10_000
MAX_FRAMES_PER_REQUEST = 64
MAX_STACK_DEPTH = 128
BUSY_THREADS = 40
GT_PREFIX = "_gt_"

IDLE_FRAMES: frozenset[tuple[str, str]] = frozenset(
    {
        ("selectors", "SelectSelector._select"),
        ("selectors", "SelectSelector.select"),
        ("selectors", "PollSelector.select"),
        ("selectors", "EpollSelector.select"),
        ("selectors", "DevpollSelector.select"),
        ("selectors", "KqueueSelector.select"),
        ("selectors", "_BaseSelectorImpl.select"),
        ("asyncio.windows_events", "IocpProactor._poll"),
        ("asyncio.windows_events", "IocpProactor.select"),
        ("queue", "Queue.get"),
        ("queue", "SimpleQueue.get"),
        ("threading", "Condition.wait"),
        ("threading", "Event.wait"),
        ("threading", "Thread.join"),
        ("threading", "Semaphore.acquire"),
        ("threading", "Barrier.wait"),
        ("threading", "Thread._wait_for_tstate_lock"),
    }
)

FRAMEWORK_PREFIXES: tuple[str, ...] = (
    "starlette",
    "fastapi",
    "anyio",
    "asyncio",
    "sharpit",
    "threading",
    "concurrent",
    "selectors",
    "queue",
    "uvicorn",
    "uvloop",
)

INTERNAL_NAMES_READ: tuple[tuple[str, str, str], ...] = (
    ("sys._current_frames", "CPython stdlib", "Snapshot the top frame of every live Python thread"),
    (
        "frame.f_code / f_back / f_lineno / f_globals / f_locals",
        "CPython frame",
        "Walk stacks and read one named local from matched carrier frames (info, context, or self)",
    ),
    (
        "code.co_name / co_qualname",
        "CPython code",
        "Identify framework, idle, application, and ground-truth frames",
    ),
    (
        "sharpit.fastapi.capture.CaptureMiddleware.__call__ (local: info)",
        "sharpit middleware",
        "Direct RequestInfo lookup on active async request stacks",
    ),
    (
        "asyncio.events.Handle._run (local: self) and Handle._context",
        "stdlib asyncio",
        "Context lookup on stdlib asyncio callback frames",
    ),
    (
        "anyio._backends._asyncio.WorkerThread.run (local: context)",
        "anyio internal",
        "Context lookup on AnyIO worker threads running sync endpoints and background tasks",
    ),
    (
        "coroutine.cr_frame (with asyncio.current_task, Task.get_coro, Task.get_context)",
        "Python data model",
        "Frame-identity check verifying the event loop's current task matches the snapshotted stack",
    ),
)


@dataclass(frozen=True)
class ProfileConfig:
    throughput_rounds: int
    warmup_rounds: int
    async_batch: int
    async_waves: int
    async_work: int
    sync_batch: int
    sync_waves: int
    sync_work: int
    threads_window_s: float
    threads_work: int
    attribution_waves: int
    attribution_slices: int
    attribution_slice_ms: float
    idle_duration_s: float
    churn_seconds: float
    churn_workers: int
    periods_ms: tuple[int, ...] = SAMPLE_PERIODS_MS
    min_ticks_per_wave: int = 0
    min_wave_s: float = 0.0
    gc_between_waves: bool = True
    planted_slowdown_pct: float = 0.0


DEFAULT_CONFIG = ProfileConfig(
    throughput_rounds=16,
    warmup_rounds=1,
    async_batch=8,
    async_waves=12,
    async_work=12_000,
    sync_batch=8,
    sync_waves=8,
    sync_work=12_000,
    threads_window_s=0.25,
    threads_work=800,
    attribution_waves=6,
    attribution_slices=4,
    attribution_slice_ms=5.0,
    idle_duration_s=1.0,
    churn_seconds=60.0,
    churn_workers=6,
    periods_ms=SAMPLE_PERIODS_MS,
    min_ticks_per_wave=MIN_TICKS_PER_WAVE,
    min_wave_s=MIN_WAVE_SECONDS,
    gc_between_waves=True,
    planted_slowdown_pct=0.0,
)

QUICK_CONFIG = ProfileConfig(
    throughput_rounds=2,
    warmup_rounds=1,
    async_batch=8,
    async_waves=2,
    async_work=10_000,
    sync_batch=8,
    sync_waves=2,
    sync_work=10_000,
    threads_window_s=0.06,
    threads_work=800,
    attribution_waves=1,
    attribution_slices=3,
    attribution_slice_ms=5.0,
    idle_duration_s=0.12,
    churn_seconds=1.2,
    churn_workers=4,
    periods_ms=SAMPLE_PERIODS_MS,
    min_ticks_per_wave=0,
    min_wave_s=0.0,
    gc_between_waves=False,
    planted_slowdown_pct=0.0,
)


def _dist_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not available"


def environment_versions() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "platform": sys.platform,
        "sharpit": sharpit.__version__,
        "fastapi": _dist_version("fastapi"),
        "starlette": _dist_version("starlette"),
        "anyio": _dist_version("anyio"),
        "uvloop": _dist_version("uvloop"),
    }


def _find_worker_run_code() -> types.CodeType | None:
    try:
        import anyio._backends._asyncio as anyio_asyncio  # noqa: PLC0415
    except ImportError:
        return None
    worker_cls = getattr(anyio_asyncio, "WorkerThread", None)
    run_fn = getattr(worker_cls, "run", None)
    code = getattr(run_fn, "__code__", None)
    return code if isinstance(code, types.CodeType) else None


def _find_handle_run_code() -> types.CodeType | None:
    run_fn = getattr(asyncio.events.Handle, "_run", None)
    code = getattr(run_fn, "__code__", None)
    return code if isinstance(code, types.CodeType) else None


def _find_capture_call_code() -> types.CodeType | None:
    call_fn = CaptureMiddleware.__dict__.get("__call__")
    code = getattr(call_fn, "__code__", None)
    return code if isinstance(code, types.CodeType) else None


def _is_framework_module(mod: str) -> bool:
    return any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in FRAMEWORK_PREFIXES)


def _non_framework_frame(frame: types.FrameType) -> tuple[str, str, int] | None:
    mod = frame.f_globals.get("__name__", "")
    if _is_framework_module(mod):
        return None
    return (mod, frame.f_code.co_qualname, frame.f_lineno)


def _gt_frame_name(frame: types.FrameType) -> str | None:
    name = frame.f_code.co_name
    return name if name.startswith(GT_PREFIX) else None


def is_idle_frame(frame: types.FrameType) -> bool:
    """Return True when the topmost frame matches the known waiting-frame list."""
    mod = frame.f_globals.get("__name__", "")
    qual = frame.f_code.co_qualname
    return (mod, qual) in IDLE_FRAMES


def _frame_in_chain(top: types.FrameType | None, target: types.FrameType) -> bool:
    cur = top
    steps = 0
    while cur is not None and steps < MAX_STACK_DEPTH:
        if cur is target:
            return True
        cur = cur.f_back
        steps += 1
    return False


def _request_id_from_context(ctx: object) -> str | None:
    if not isinstance(ctx, contextvars.Context):
        return None
    info = ctx.get(REQUEST)
    if isinstance(info, RequestInfo):
        return info.id
    return None


@dataclass
class _RequestBucket:
    samples: int = 0
    frames: dict[tuple[str, str, int], int] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class AttributionSample:
    request_id: str | None
    ground_truth_fn: str
    source: str


@dataclass(frozen=True)
class SamplerStats:
    ticks: int
    total_samples: int
    idle_samples: int
    active_samples: int
    outside_samples: int
    request_count: int
    truncated: bool
    error_count: int
    error_samples: tuple[str, ...]
    attribution_samples: tuple[AttributionSample, ...]
    top_frames: dict[tuple[str, str], int]
    tick_durations_s: tuple[float, ...] = ()


@dataclass(frozen=True)
class _PendingAttribution:
    tid: int
    anchor_frame: types.FrameType
    request_id: str
    app_frame: tuple[str, str, int]
    gt_name: str | None
    source: str


@dataclass(frozen=True)
class _WalkResult:
    app_frame: tuple[str, str, int]
    gt_name: str | None
    request_id: str | None
    source: str
    pending: _PendingAttribution | None


class StackSampler:
    """Minimal daemon-thread sampler built on ``sys._current_frames()``."""

    def __init__(
        self,
        period_s: float,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        loop_tid: int | None = None,
        record_attribution: bool = False,
        target_tids: set[int] | None = None,
        record_top_frames: bool = False,
        record_tick_durations: bool = False,
    ) -> None:
        self._period_s = period_s
        self._loop = loop
        self._loop_tid = loop_tid
        self._record_attribution = record_attribution
        self._target_tids = target_tids
        self._record_top_frames = record_top_frames
        self._record_tick_durations = record_tick_durations
        self._worker_code = _find_worker_run_code()
        self._handle_code = _find_handle_run_code()
        self._capture_code = _find_capture_call_code()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._self_tid: int | None = None
        self._ticks = 0
        self._total_samples = 0
        self._idle_samples = 0
        self._active_samples = 0
        self._outside_samples = 0
        self._truncated = False
        self._requests: dict[str, _RequestBucket] = {}
        self._errors = 0
        self._error_samples: list[str] = []
        self._attribution: list[AttributionSample] = []
        self._top_frames: dict[tuple[str, str], int] = {}
        self._tick_durations_s: list[float] = []

    def start(self) -> None:
        self._stop_event.clear()
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run, name="sharpit-stack-sampler", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=2.0)

    def stop(self) -> SamplerStats:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2.0, self._period_s * 10))
            self._thread = None
        return self.stats()

    def stats(self) -> SamplerStats:
        return SamplerStats(
            ticks=self._ticks,
            total_samples=self._total_samples,
            idle_samples=self._idle_samples,
            active_samples=self._active_samples,
            outside_samples=self._outside_samples,
            request_count=len(self._requests),
            truncated=self._truncated,
            error_count=self._errors,
            error_samples=tuple(self._error_samples),
            attribution_samples=tuple(self._attribution),
            top_frames=dict(self._top_frames),
            tick_durations_s=tuple(self._tick_durations_s),
        )

    def _run_tick(self) -> None:
        if self._record_tick_durations:
            started = time.perf_counter()
            self._sample_once()
            self._tick_durations_s.append(time.perf_counter() - started)
        else:
            self._sample_once()

    def _run(self) -> None:
        self._self_tid = threading.get_ident()
        self._ready_event.set()
        if self._stop_event.wait(self._period_s * 0.5):
            return
        next_tick = time.perf_counter()
        while not self._stop_event.is_set():
            try:
                self._run_tick()
            except Exception as exc:  # noqa: BLE001 - churn measurement counts sampler errors
                self._errors += 1
                if len(self._error_samples) < 5:
                    self._error_samples.append(f"{type(exc).__name__}: {exc}")
            next_tick += self._period_s
            remaining = next_tick - time.perf_counter()
            if remaining < -self._period_s:
                next_tick = time.perf_counter()
            elif remaining > 0 and self._stop_event.wait(remaining):
                return

    def _current_task_anchor(self) -> tuple[asyncio.Task[Any] | None, types.FrameType | None]:
        if self._loop is None:
            return None, None
        try:
            task = asyncio.current_task(self._loop)
        except RuntimeError:
            return None, None
        if task is None:
            return None, None
        coro = task.get_coro()
        cr_frame = getattr(coro, "cr_frame", None)
        if not isinstance(cr_frame, types.FrameType):
            return task, None
        return task, cr_frame

    def _sample_once(self) -> None:
        self._ticks += 1
        frames = sys._current_frames()  # pyright: ignore[reportPrivateUsage]
        task, cr_frame = self._current_task_anchor()
        pending: list[_PendingAttribution] = []
        try:
            for tid, top_frame in frames.items():
                if tid == self._self_tid:
                    continue
                if self._target_tids is not None and tid not in self._target_tids:
                    continue
                self._handle_thread(tid, top_frame, task, cr_frame, pending)
            if pending:
                self._confirm_pending(pending)
        finally:
            pending.clear()
            frames.clear()
            task = None
            cr_frame = None

    def _handle_thread(
        self,
        tid: int,
        top_frame: types.FrameType,
        task: asyncio.Task[Any] | None,
        cr_frame: types.FrameType | None,
        pending: list[_PendingAttribution],
    ) -> None:
        self._total_samples += 1
        if self._record_top_frames:
            top_key = (top_frame.f_globals.get("__name__", ""), top_frame.f_code.co_qualname)
            self._top_frames[top_key] = self._top_frames.get(top_key, 0) + 1
        if is_idle_frame(top_frame):
            self._idle_samples += 1
            return
        self._active_samples += 1
        use_task = task if tid == self._loop_tid else None
        use_cr = cr_frame if tid == self._loop_tid else None
        walk = self._walk_stack(tid, top_frame, use_task, use_cr)
        if walk.pending is not None:
            pending.append(walk.pending)
        else:
            self._commit(walk.request_id, walk.app_frame, walk.gt_name, walk.source)

    def _extract_carrier(
        self,
        cur: types.FrameType,
        prev: types.FrameType | None,
    ) -> tuple[str | None, tuple[types.FrameType, str, str] | None]:
        code = cur.f_code
        if code is self._capture_code:
            info = cur.f_locals.get("info")
            if isinstance(info, RequestInfo):
                return info.id, None
        if prev is not None and code is self._worker_code:
            req_id = _request_id_from_context(cur.f_locals.get("context"))
            if req_id is not None:
                return None, (prev, req_id, "anyio-worker")
        if prev is not None and code is self._handle_code:
            handle = cur.f_locals.get("self")
            req_id = _request_id_from_context(getattr(handle, "_context", None))
            if req_id is not None:
                return None, (prev, req_id, "asyncio-handle")
        return None, None

    def _match_task_id(
        self,
        cur: types.FrameType,
        task: asyncio.Task[Any] | None,
        cr_frame: types.FrameType | None,
    ) -> str | None:
        if task is None or cr_frame is None or cur is not cr_frame:
            return None
        return _request_id_from_context(task.get_context())

    def _update_carrier(
        self,
        cur: types.FrameType,
        prev: types.FrameType | None,
        pending_pair: tuple[types.FrameType, str, str] | None,
        task: asyncio.Task[Any] | None,
        cr_frame: types.FrameType | None,
    ) -> tuple[str | None, tuple[types.FrameType, str, str] | None]:
        found_direct, found_pending = self._extract_carrier(cur, prev)
        if found_direct is not None:
            return found_direct, pending_pair
        if pending_pair is not None:
            return None, pending_pair
        if found_pending is not None:
            return None, found_pending
        task_id = self._match_task_id(cur, task, cr_frame)
        if task_id is not None:
            return None, (cur, task_id, "current-task")
        return None, None

    def _walk_stack(
        self,
        tid: int,
        top_frame: types.FrameType,
        task: asyncio.Task[Any] | None,
        cr_frame: types.FrameType | None,
    ) -> _WalkResult:
        top_tuple = (top_frame.f_globals.get("__name__", ""), top_frame.f_code.co_qualname, top_frame.f_lineno)
        app_frame: tuple[str, str, int] | None = None
        gt_name: str | None = None
        direct_id: str | None = None
        pending_pair: tuple[types.FrameType, str, str] | None = None
        cur: types.FrameType | None = top_frame
        prev: types.FrameType | None = None
        depth = 0
        while cur is not None and depth < MAX_STACK_DEPTH:
            if app_frame is None:
                app_frame = _non_framework_frame(cur)
            if self._record_attribution and gt_name is None:
                gt_name = _gt_frame_name(cur)
            if direct_id is None:
                direct_id, pending_pair = self._update_carrier(cur, prev, pending_pair, task, cr_frame)
            prev = cur
            cur = cur.f_back
            depth += 1
        chosen_frame = app_frame if app_frame is not None else top_tuple
        return self._resolve_walk(tid, chosen_frame, gt_name, direct_id, pending_pair)

    def _resolve_walk(
        self,
        tid: int,
        chosen_frame: tuple[str, str, int],
        gt_name: str | None,
        direct_id: str | None,
        pending_pair: tuple[types.FrameType, str, str] | None,
    ) -> _WalkResult:
        if direct_id is not None:
            return _WalkResult(chosen_frame, gt_name, direct_id, "capture-middleware", None)
        if pending_pair is not None:
            anchor, req_id, source = pending_pair
            item = _PendingAttribution(tid, anchor, req_id, chosen_frame, gt_name, source)
            return _WalkResult(chosen_frame, gt_name, None, source, item)
        return _WalkResult(chosen_frame, gt_name, None, "none", None)

    def _confirm_pending(self, pending: list[_PendingAttribution]) -> None:
        frames_after = sys._current_frames()  # pyright: ignore[reportPrivateUsage]
        try:
            for item in pending:
                still_active = _frame_in_chain(frames_after.get(item.tid), item.anchor_frame)
                req_id = item.request_id if still_active else None
                source = item.source if still_active else "unconfirmed"
                self._commit(req_id, item.app_frame, item.gt_name, source)
        finally:
            frames_after.clear()

    def _commit(
        self,
        req_id: str | None,
        app_frame: tuple[str, str, int],
        gt_name: str | None,
        source: str,
    ) -> None:
        if self._record_attribution and gt_name is not None:
            self._attribution.append(AttributionSample(req_id, gt_name, source))
        if req_id is None:
            self._outside_samples += 1
            return
        bucket = self._requests.get(req_id)
        if bucket is None:
            if len(self._requests) >= MAX_REQUESTS:
                self._truncated = True
                return
            bucket = _RequestBucket()
            self._requests[req_id] = bucket
        bucket.samples += 1
        if app_frame in bucket.frames or len(bucket.frames) < MAX_FRAMES_PER_REQUEST:
            bucket.frames[app_frame] = bucket.frames.get(app_frame, 0) + 1


def retained_frame_count(root: object) -> int:
    """Count any Python frame or traceback objects reachable from ``root``."""
    seen: set[int] = set()
    queue_objs: deque[object] = deque([root])
    found = 0
    while queue_objs:
        obj = queue_objs.popleft()
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(obj, (types.FrameType, types.TracebackType)):
            found += 1
            continue
        if isinstance(obj, (str, bytes, int, float, bool, type(None), types.CodeType, types.FunctionType, type)):
            continue
        _enqueue_children(obj, queue_objs)
    return found


def _enqueue_children(obj: object, queue_objs: deque[object]) -> None:
    if isinstance(obj, dict):
        mapping = cast("dict[object, object]", obj)
        queue_objs.extend(mapping.keys())
        queue_objs.extend(mapping.values())
    elif isinstance(obj, (list, tuple, set, frozenset, deque)):
        queue_objs.extend(cast("Iterable[object]", obj))
    elif hasattr(obj, "__dict__"):
        queue_objs.append(obj.__dict__)


# ---------------------------------------------------------------------------
# Workloads and 1. Paired throughput
# ---------------------------------------------------------------------------


def _cpu_leaf(iters: int) -> int:
    total = 0
    for i in range(iters):
        total = (total * 31 + i) & 0xFFFF_FFFF
    return total


def _cpu_depth_3(iters: int) -> int:
    return _cpu_leaf(iters)


def _cpu_depth_2(iters: int) -> int:
    return _cpu_depth_3(iters)


def _cpu_depth_1(iters: int) -> int:
    return _cpu_depth_2(iters)


def _make_scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"user-agent", b"bench")],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
    }


async def _receive_empty() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send_noop(_message: Message) -> None:
    return None


def _build_bench_app(async_work: int, sync_work: int) -> tuple[fastapi.FastAPI, SharpitHandle]:
    app = fastapi.FastAPI()

    @app.get("/async-work")
    async def async_work_ep() -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        half = max(1, async_work // 2)
        acc = _cpu_depth_1(half)
        await asyncio.sleep(0)
        acc ^= _cpu_depth_1(half)
        return PlainTextResponse(str(acc & 0xFF))

    @app.get("/sync-work")
    def sync_work_ep() -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        acc = _cpu_depth_1(sync_work)
        return PlainTextResponse(str(acc & 0xFF))

    handle = install(app, enabled="ON", show_banner=False)
    return app, handle


async def _run_asgi_requests(app: fastapi.FastAPI, path: str, batch: int, total_requests: int) -> float:
    started = time.perf_counter()
    remaining = total_requests
    while remaining > 0:
        step = min(batch, remaining)
        tasks = [asyncio.create_task(app(_make_scope(path), _receive_empty, _send_noop)) for _ in range(step)]
        await asyncio.gather(*tasks)
        remaining -= step
    return time.perf_counter() - started


def _busy_work_leaf(payload: bytes, iters: int) -> int:
    digest = hashlib.sha256(payload).digest()
    return _cpu_leaf(iters) ^ digest[0]


def _busy_work_depth_2(payload: bytes, iters: int) -> int:
    return _busy_work_leaf(payload, iters)


def _busy_work_depth_1(payload: bytes, iters: int) -> int:
    return _busy_work_depth_2(payload, iters)


class _BusyThreadPool:
    """Pool of continuously busy worker threads (mixed GIL-releasing C and Python stack work)."""

    def __init__(self, count: int, iters: int) -> None:
        self._count = count
        self._iters = iters
        self._stop = False
        self._planted_every = 0
        self._counts = [0] * count
        self._payload = b"a" * 16_384
        self._threads = [
            threading.Thread(target=self._worker, args=(idx,), name=f"busy-worker-{idx}", daemon=True)
            for idx in range(count)
        ]
        for th in self._threads:
            th.start()
        time.sleep(0.05)

    def _worker(self, idx: int) -> None:
        payload = self._payload
        iters = self._iters
        local_n = idx % 20
        while not self._stop:
            _busy_work_depth_1(payload, iters)
            every = self._planted_every
            if every > 0:
                local_n += 1
                if local_n >= every:
                    local_n = 0
                    _busy_work_depth_1(payload, iters)
            self._counts[idx] += 1

    def measure_window(self, window_s: float, *, planted_extra_every: int = 0) -> tuple[float, float]:
        self._planted_every = planted_extra_every
        try:
            before = sum(self._counts)
            started = time.perf_counter()
            time.sleep(window_s)
            elapsed = time.perf_counter() - started
            after = sum(self._counts)
            return float(after - before), elapsed
        finally:
            self._planted_every = 0

    def close(self) -> None:
        self._stop = True
        for th in self._threads:
            th.join(timeout=2.0)


def percentile(sorted_values: Sequence[float], p: float) -> float:
    """Linearly interpolated percentile on a non-empty sorted sequence (``0.0 <= p <= 1.0``)."""
    if not sorted_values:
        raise ValueError("percentile requires at least one value")
    pos = p * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (pos - lo) * (sorted_values[hi] - sorted_values[lo])


def bootstrap_median_ci(
    values: Sequence[float],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float, float]:
    """Return ``(median, ci_low, ci_high)`` using a deterministic 95 % percentile bootstrap."""
    if not values:
        raise ValueError("bootstrap_median_ci requires at least one value")
    if resamples < 1:
        raise ValueError("resamples must be at least 1")
    seq = [float(v) for v in values]
    med = float(statistics.median(seq))
    if len(seq) == 1:
        return med, med, med
    rng = random.Random(seed)
    n = len(seq)
    boots = sorted(float(statistics.median(rng.choices(seq, k=n))) for _ in range(resamples))
    return med, percentile(boots, 0.025), percentile(boots, 0.975)


def target_wave_seconds(
    periods_ms: Sequence[int],
    *,
    min_ticks: int = MIN_TICKS_PER_WAVE,
    min_wave_s: float = MIN_WAVE_SECONDS,
) -> float:
    """Minimum duration of one timed wave so it holds at least ``min_ticks`` ticks at the slowest period."""
    tick_window = (min_ticks * WAVE_TICK_HEADROOM * max(periods_ms) / 1000.0) if (min_ticks > 0 and periods_ms) else 0.0
    return max(min_wave_s, tick_window)


@dataclass(frozen=True)
class _SideSample:
    work: float
    elapsed_s: float
    ticks: int = 0
    active_samples: int = 0
    total_samples: int = 0
    tick_durations_s: tuple[float, ...] = ()


@dataclass(frozen=True)
class _ModeSpec:
    name: str
    period_ms: int | None
    run_a: Callable[[], _SideSample]
    run_b: Callable[[], _SideSample]


@dataclass
class _ModeAccumulator:
    spec: _ModeSpec
    a_vals: list[float] = field(default_factory=lambda: [])
    b_vals: list[float] = field(default_factory=lambda: [])
    pair_losses: list[float] = field(default_factory=lambda: [])
    wave_durations: list[float] = field(default_factory=lambda: [])
    wave_ticks: list[int] = field(default_factory=lambda: [])
    active_samples: int = 0
    total_samples: int = 0
    tick_durations_s: list[float] = field(default_factory=lambda: [])


@dataclass(frozen=True)
class ThroughputRow:
    workload: str
    mode: str
    unit: str
    rounds: int
    a_median: float
    b_median: float
    median_loss_pct: float
    ci_low_pct: float
    ci_high_pct: float
    spread_pct: float
    min_ticks_per_wave: int
    active_samples: int
    total_samples: int
    period_ms: int | None = None
    tick_count: int = 0
    tick_mean_ms: float = 0.0
    tick_p95_ms: float = 0.0
    mean_wave_s: float = 0.0

    @property
    def ci_half_width_pct(self) -> float:
        return (self.ci_high_pct - self.ci_low_pct) / 2.0

    @property
    def tick_mean_share_pct(self) -> float:
        if not self.period_ms:
            return 0.0
        return self.tick_mean_ms / self.period_ms * 100.0

    @property
    def tick_p95_share_pct(self) -> float:
        if not self.period_ms:
            return 0.0
        return self.tick_p95_ms / self.period_ms * 100.0


def _run_side(fn: Callable[[], _SideSample], *, gc_between_waves: bool) -> _SideSample:
    if gc_between_waves:
        gc.collect()
    return fn()


def _run_sandwich(
    spec: _ModeSpec,
    *,
    reverse: bool,
    gc_between_waves: bool,
) -> tuple[tuple[_SideSample, _SideSample], tuple[_SideSample, _SideSample]]:
    """Run one symmetric ABBA (or BAAB when ``reverse`` is True) sandwich to cancel linear drift."""
    if not reverse:
        a1 = _run_side(spec.run_a, gc_between_waves=gc_between_waves)
        b1 = _run_side(spec.run_b, gc_between_waves=gc_between_waves)
        b2 = _run_side(spec.run_b, gc_between_waves=gc_between_waves)
        a2 = _run_side(spec.run_a, gc_between_waves=gc_between_waves)
    else:
        b1 = _run_side(spec.run_b, gc_between_waves=gc_between_waves)
        a1 = _run_side(spec.run_a, gc_between_waves=gc_between_waves)
        a2 = _run_side(spec.run_a, gc_between_waves=gc_between_waves)
        b2 = _run_side(spec.run_b, gc_between_waves=gc_between_waves)
    return (a1, a2), (b1, b2)


def _record_sandwich(
    acc: _ModeAccumulator,
    a_pair: tuple[_SideSample, _SideSample],
    b_pair: tuple[_SideSample, _SideSample],
) -> None:
    a1, a2 = a_pair
    b1, b2 = b_pair
    a_tps = (a1.work + a2.work) / (a1.elapsed_s + a2.elapsed_s)
    b_tps = (b1.work + b2.work) / (b1.elapsed_s + b2.elapsed_s)
    acc.a_vals.append(a_tps)
    acc.b_vals.append(b_tps)
    acc.pair_losses.append((a_tps - b_tps) / a_tps * 100.0)
    acc.wave_durations.extend((a1.elapsed_s, a2.elapsed_s, b1.elapsed_s, b2.elapsed_s))
    acc.wave_ticks.extend((b1.ticks, b2.ticks))
    acc.active_samples += b1.active_samples + b2.active_samples
    acc.total_samples += b1.total_samples + b2.total_samples
    acc.tick_durations_s.extend(b1.tick_durations_s)
    acc.tick_durations_s.extend(b2.tick_durations_s)


def _build_throughput_row(workload: str, unit: str, acc: _ModeAccumulator) -> ThroughputRow:
    med_loss, ci_low, ci_high = bootstrap_median_ci(acc.pair_losses)
    sorted_ticks = sorted(acc.tick_durations_s)
    tick_mean_ms = statistics.mean(sorted_ticks) * 1000.0 if sorted_ticks else 0.0
    tick_p95_ms = percentile(sorted_ticks, 0.95) * 1000.0 if sorted_ticks else 0.0
    min_ticks = min(acc.wave_ticks) if acc.spec.period_ms is not None and acc.wave_ticks else 0
    return ThroughputRow(
        workload=workload,
        mode=acc.spec.name,
        unit=unit,
        rounds=len(acc.pair_losses),
        a_median=statistics.median(acc.a_vals),
        b_median=statistics.median(acc.b_vals),
        median_loss_pct=med_loss,
        ci_low_pct=ci_low,
        ci_high_pct=ci_high,
        spread_pct=max(acc.pair_losses) - min(acc.pair_losses),
        min_ticks_per_wave=min_ticks,
        active_samples=acc.active_samples,
        total_samples=acc.total_samples,
        period_ms=acc.spec.period_ms,
        tick_count=len(sorted_ticks),
        tick_mean_ms=tick_mean_ms,
        tick_p95_ms=tick_p95_ms,
        mean_wave_s=statistics.mean(acc.wave_durations),
    )


def _interleaved_throughput(
    workload: str,
    unit: str,
    modes: Sequence[_ModeSpec],
    *,
    rounds: int,
    warmup: int,
    gc_between_waves: bool,
) -> list[ThroughputRow]:
    for _ in range(warmup):
        for spec in modes:
            _run_side(spec.run_a, gc_between_waves=gc_between_waves)
            _run_side(spec.run_b, gc_between_waves=gc_between_waves)

    accumulators = [_ModeAccumulator(spec) for spec in modes]
    mode_count = len(accumulators)
    for round_idx in range(rounds):
        offset = round_idx % mode_count
        rotated = accumulators[offset:] + accumulators[:offset]
        reverse = round_idx % 2 == 1
        for acc in rotated:
            a_pair, b_pair = _run_sandwich(acc.spec, reverse=reverse, gc_between_waves=gc_between_waves)
            _record_sandwich(acc, a_pair, b_pair)

    return [_build_throughput_row(workload, unit, acc) for acc in accumulators]


def _calibrate_endpoint_waves(
    app: fastapi.FastAPI,
    loop: asyncio.AbstractEventLoop,
    path: str,
    batch: int,
    base_waves: int,
    target_s: float,
    *,
    planted: bool,
) -> int:
    if target_s <= 0.0:
        return base_waves
    probe_reqs = batch * base_waves
    loop.run_until_complete(_run_asgi_requests(app, path, batch, probe_reqs))
    rates = [probe_reqs / loop.run_until_complete(_run_asgi_requests(app, path, batch, probe_reqs)) for _ in range(3)]
    needed = max(base_waves, math.ceil(statistics.median(rates) * target_s / batch))
    if planted:
        needed = ((needed + 4) // 5) * 5
    return needed


def _measure_endpoint_throughput(
    workload: str,
    app: fastapi.FastAPI,
    loop: asyncio.AbstractEventLoop,
    path: str,
    batch: int,
    base_waves: int,
    cfg: ProfileConfig,
) -> list[ThroughputRow]:
    loop_tid = threading.get_ident()
    target_s = target_wave_seconds(cfg.periods_ms, min_ticks=cfg.min_ticks_per_wave, min_wave_s=cfg.min_wave_s)
    planted = cfg.planted_slowdown_pct > 0.0
    waves = _calibrate_endpoint_waves(app, loop, path, batch, base_waves, target_s, planted=planted)
    reqs_a = batch * waves

    def run_off() -> _SideSample:
        elapsed = loop.run_until_complete(_run_asgi_requests(app, path, batch, reqs_a))
        return _SideSample(work=float(reqs_a), elapsed_s=elapsed)

    def make_on(period_ms: int) -> Callable[[], _SideSample]:
        def _run() -> _SideSample:
            sampler = StackSampler(period_ms / 1000.0, loop=loop, loop_tid=loop_tid, record_tick_durations=True)
            sampler.start()
            try:
                elapsed = loop.run_until_complete(_run_asgi_requests(app, path, batch, reqs_a))
            finally:
                stats = sampler.stop()
            return _SideSample(
                work=float(reqs_a),
                elapsed_s=elapsed,
                ticks=stats.ticks,
                active_samples=stats.active_samples,
                total_samples=stats.total_samples,
                tick_durations_s=stats.tick_durations_s,
            )

        return _run

    modes: list[_ModeSpec] = [_ModeSpec("A/A off vs off", None, run_off, run_off)]
    if planted:
        extra = max(1, round(reqs_a * cfg.planted_slowdown_pct / 100.0))
        reqs_b = reqs_a + extra

        def run_planted() -> _SideSample:
            elapsed = loop.run_until_complete(_run_asgi_requests(app, path, batch, reqs_b))
            return _SideSample(work=float(reqs_a), elapsed_s=elapsed)

        modes.append(_ModeSpec(f"planted +{cfg.planted_slowdown_pct:.0f}%", None, run_off, run_planted))
    else:
        modes.extend(
            _ModeSpec(f"{period_ms} ms", period_ms, run_off, make_on(period_ms)) for period_ms in cfg.periods_ms
        )

    return _interleaved_throughput(
        workload,
        "req/s",
        modes,
        rounds=cfg.throughput_rounds,
        warmup=cfg.warmup_rounds,
        gc_between_waves=cfg.gc_between_waves,
    )


def _measure_busy_threads_throughput(cfg: ProfileConfig) -> list[ThroughputRow]:
    pool = _BusyThreadPool(BUSY_THREADS, cfg.threads_work)
    target_s = target_wave_seconds(cfg.periods_ms, min_ticks=cfg.min_ticks_per_wave, min_wave_s=cfg.min_wave_s)
    window_s = max(cfg.threads_window_s, target_s)
    try:

        def run_off() -> _SideSample:
            work, elapsed = pool.measure_window(window_s)
            return _SideSample(work=work, elapsed_s=elapsed)

        def make_on(period_ms: int) -> Callable[[], _SideSample]:
            def _run() -> _SideSample:
                sampler = StackSampler(period_ms / 1000.0, record_tick_durations=True)
                sampler.start()
                try:
                    work, elapsed = pool.measure_window(window_s)
                finally:
                    stats = sampler.stop()
                return _SideSample(
                    work=work,
                    elapsed_s=elapsed,
                    ticks=stats.ticks,
                    active_samples=stats.active_samples,
                    total_samples=stats.total_samples,
                    tick_durations_s=stats.tick_durations_s,
                )

            return _run

        modes: list[_ModeSpec] = [_ModeSpec("A/A off vs off", None, run_off, run_off)]
        if cfg.planted_slowdown_pct > 0.0:
            extra_every = max(1, round(100.0 / cfg.planted_slowdown_pct))

            def run_planted() -> _SideSample:
                work, elapsed = pool.measure_window(window_s, planted_extra_every=extra_every)
                return _SideSample(work=work, elapsed_s=elapsed)

            modes.append(_ModeSpec(f"planted +{cfg.planted_slowdown_pct:.0f}%", None, run_off, run_planted))
        else:
            modes.extend(
                _ModeSpec(f"{period_ms} ms", period_ms, run_off, make_on(period_ms)) for period_ms in cfg.periods_ms
            )

        return _interleaved_throughput(
            f"{BUSY_THREADS} busy threads",
            "ops/s",
            modes,
            rounds=cfg.throughput_rounds,
            warmup=cfg.warmup_rounds,
            gc_between_waves=cfg.gc_between_waves,
        )
    finally:
        pool.close()


def run_throughput(cfg: ProfileConfig) -> list[ThroughputRow]:
    """Measure paired throughput across async endpoint, sync endpoint, and 40 busy threads."""
    app, handle = _build_bench_app(cfg.async_work, cfg.sync_work)
    loop = asyncio.new_event_loop()
    try:
        # Build the middleware stack before timing starts.
        loop.run_until_complete(app(_make_scope("/async-work"), _receive_empty, _send_noop))
        loop.run_until_complete(app(_make_scope("/sync-work"), _receive_empty, _send_noop))
        rows: list[ThroughputRow] = []
        rows.extend(
            _measure_endpoint_throughput(
                "async endpoint", app, loop, "/async-work", cfg.async_batch, cfg.async_waves, cfg
            )
        )
        rows.extend(
            _measure_endpoint_throughput("sync endpoint", app, loop, "/sync-work", cfg.sync_batch, cfg.sync_waves, cfg)
        )
        rows.extend(_measure_busy_threads_throughput(cfg))
        return rows
    finally:
        loop.close()
        handle.uninstall_capture()


# ---------------------------------------------------------------------------
# 2. Attribution with independent 1-to-1 function-name ground truth + uvloop
# ---------------------------------------------------------------------------


def _rename_fn(fn: types.FunctionType, new_name: str) -> Any:
    new_code = fn.__code__.replace(co_name=new_name, co_qualname=new_name)
    return types.FunctionType(new_code, fn.__globals__, new_name, fn.__defaults__, fn.__closure__)


def _burn_slice(slice_s: float) -> int:
    deadline = time.perf_counter() + slice_s
    acc = 0
    while time.perf_counter() < deadline:
        acc ^= _cpu_leaf(1_500)
    return acc


def _make_async_gt_worker(name: str, ground_truth: dict[str, str], slices: int, slice_ms: float) -> Any:
    slice_s = slice_ms / 1000.0

    async def _template() -> int:
        info = REQUEST.get()
        if isinstance(info, RequestInfo):
            ground_truth[info.id] = name
        acc = 0
        for _ in range(slices):
            acc ^= _burn_slice(slice_s)
            await asyncio.sleep(0)
        return acc

    return _rename_fn(_template, name)


def _make_sync_gt_worker(name: str, ground_truth: dict[str, str], work_ms: float) -> Any:
    work_s = work_ms / 1000.0

    def _template() -> int:
        info = REQUEST.get()
        if isinstance(info, RequestInfo):
            ground_truth[info.id] = name
        return _burn_slice(work_s)

    return _rename_fn(_template, name)


def _make_outside_gt_worker(name: str, stop_event: threading.Event) -> Any:
    payload = b"o" * 8_192

    def _template() -> int:
        acc = 0
        while not stop_event.is_set():
            acc ^= _busy_work_leaf(payload, 800)
        return acc

    return _rename_fn(_template, name)


@dataclass(frozen=True)
class AttributionRow:
    category: str
    total: int
    right: int
    wrong: int
    unknown: int

    @property
    def right_pct(self) -> float:
        return (self.right / self.total * 100.0) if self.total else 0.0


@dataclass(frozen=True)
class CrossThreadProbe:
    ok: bool
    detail: str


@dataclass(frozen=True)
class UvloopReport:
    available: bool
    detail: str
    cross_thread: CrossThreadProbe | None
    rows: tuple[AttributionRow, ...]


@dataclass(frozen=True)
class AttributionReport:
    rows: tuple[AttributionRow, ...]
    stdlib_cross_thread: CrossThreadProbe
    uvloop: UvloopReport


def _classify_sample(
    sample: AttributionSample,
    ground_truth: dict[str, str],
    *,
    expect_outside: bool,
) -> str:
    if expect_outside:
        return "right" if sample.request_id is None else "wrong"
    if sample.request_id is None:
        return "unknown"
    return "right" if ground_truth.get(sample.request_id) == sample.ground_truth_fn else "wrong"


def evaluate_attribution(
    samples: tuple[AttributionSample, ...],
    ground_truth: dict[str, str],
    prefix: str,
    *,
    expect_outside: bool = False,
) -> AttributionRow:
    """Compare each sampler attribution against the independent 1-to-1 function-name ground truth."""
    counts = {"right": 0, "wrong": 0, "unknown": 0}
    for sample in samples:
        if sample.ground_truth_fn.startswith(prefix):
            verdict = _classify_sample(sample, ground_truth, expect_outside=expect_outside)
            counts[verdict] += 1
    right, wrong, unknown = counts["right"], counts["wrong"], counts["unknown"]
    return AttributionRow(prefix, right + wrong + unknown, right, wrong, unknown)


def _build_attribution_app(
    ground_truth: dict[str, str],
    slices: int,
    slice_ms: float,
    counts: tuple[int, int, int, int],
) -> tuple[fastapi.FastAPI, SharpitHandle]:
    """Build parameterized routes backed by one uniquely named function per request."""
    async_n, sync_n, child_n, bg_n = counts
    sync_work_ms = max(30.0, slices * slice_ms * 2.5)
    async_workers = [
        _make_async_gt_worker(f"{GT_PREFIX}async_{i}", ground_truth, slices, slice_ms) for i in range(async_n)
    ]
    sync_workers = [_make_sync_gt_worker(f"{GT_PREFIX}sync_{i}", ground_truth, sync_work_ms) for i in range(sync_n)]
    child_workers = [
        _make_async_gt_worker(f"{GT_PREFIX}child_{i}", ground_truth, slices, slice_ms) for i in range(child_n)
    ]
    bg_workers = [_make_sync_gt_worker(f"{GT_PREFIX}bg_{i}", ground_truth, sync_work_ms) for i in range(bg_n)]
    app = fastapi.FastAPI()

    @app.get("/attr/async/{idx}")
    async def async_route(idx: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        if idx < 0:
            return PlainTextResponse("warmup")
        return PlainTextResponse(str(await async_workers[idx]()))

    @app.get("/attr/sync/{idx}")
    def sync_route(idx: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        if idx < 0:
            return PlainTextResponse("warmup")
        return PlainTextResponse(str(sync_workers[idx]()))

    @app.get("/attr/child/{idx}")
    async def child_route(idx: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        if idx < 0:
            return PlainTextResponse("warmup")
        return PlainTextResponse(str(await asyncio.create_task(child_workers[idx]())))

    @app.get("/attr/bg/{idx}")
    async def bg_route(  # pyright: ignore[reportUnusedFunction]
        idx: int, background_tasks: fastapi.BackgroundTasks
    ) -> PlainTextResponse:
        if idx >= 0:
            background_tasks.add_task(bg_workers[idx])
        return PlainTextResponse("ok")

    handle = install(app, enabled="ON", show_banner=False)
    return app, handle


async def _drive_unique_waves(app: fastapi.FastAPI, path_prefix: str, batch: int, waves: int) -> None:
    for wave in range(waves):
        base = wave * batch
        tasks = [
            asyncio.create_task(app(_make_scope(f"{path_prefix}/{base + slot}"), _receive_empty, _send_noop))
            for slot in range(batch)
        ]
        await asyncio.gather(*tasks)


def _inspect_loop_task(
    loop: asyncio.AbstractEventLoop,
    expected_task: list[asyncio.Task[Any]],
    expected_req_id: str,
) -> CrossThreadProbe:
    try:
        task = asyncio.current_task(loop)
    except Exception as exc:  # noqa: BLE001
        return CrossThreadProbe(False, f"{type(exc).__name__}: {exc}")
    if task is None:
        return CrossThreadProbe(False, "returned None")
    if not expected_task or task is not expected_task[0]:
        return CrossThreadProbe(False, "returned different task")
    req_id = _request_id_from_context(task.get_context())
    if req_id != expected_req_id:
        return CrossThreadProbe(False, f"context mismatch ({req_id!r})")
    return CrossThreadProbe(True, "matched task and context")


def _probe_cross_thread_current_task(loop: asyncio.AbstractEventLoop) -> CrossThreadProbe:
    """Verify whether another thread sees the loop's exact active task and its REQUEST context."""
    outcome: list[CrossThreadProbe] = []
    started = threading.Event()
    done = threading.Event()
    expected_task: list[asyncio.Task[Any]] = []
    probe_info = RequestInfo("probe-req", "ctx", "GET", "/probe", None, 0, None)

    def _observer() -> None:
        started.wait(timeout=1.0)
        try:
            outcome.append(_inspect_loop_task(loop, expected_task, probe_info.id))
        finally:
            done.set()

    async def _busy() -> None:
        current = asyncio.current_task()
        if current is not None:
            expected_task.append(current)
        token = REQUEST.set(probe_info)
        th = threading.Thread(target=_observer, name="current-task-probe", daemon=True)
        try:
            th.start()
            started.set()
            deadline = time.perf_counter() + 0.15
            while not done.is_set() and time.perf_counter() < deadline:
                _cpu_leaf(1_000)
            th.join(timeout=1.0)
        finally:
            REQUEST.reset(token)

    loop.run_until_complete(_busy())
    return outcome[0] if outcome else CrossThreadProbe(False, "probe did not run")


def _check_uvloop(cfg: ProfileConfig) -> UvloopReport:
    if sys.platform != "linux":
        return UvloopReport(False, f"not available (platform={sys.platform})", None, ())
    try:
        import uvloop  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError:
        return UvloopReport(False, "not available (uvloop not installed)", None, ())

    batch = 6
    total_per_kind = batch * cfg.attribution_waves
    ground_truth: dict[str, str] = {}
    app, handle = _build_attribution_app(
        ground_truth,
        cfg.attribution_slices,
        cfg.attribution_slice_ms,
        (total_per_kind, total_per_kind, total_per_kind, 0),
    )
    loop = uvloop.new_event_loop()
    try:
        for prefix in ("/attr/async/-1", "/attr/sync/-1", "/attr/child/-1"):
            loop.run_until_complete(app(_make_scope(prefix), _receive_empty, _send_noop))
        probe = _probe_cross_thread_current_task(loop)
        sampler = StackSampler(0.010, loop=loop, loop_tid=threading.get_ident(), record_attribution=True)
        sampler.start()
        try:
            loop.run_until_complete(_drive_unique_waves(app, "/attr/async", batch, cfg.attribution_waves))
            loop.run_until_complete(_drive_unique_waves(app, "/attr/sync", batch, cfg.attribution_waves))
            loop.run_until_complete(_drive_unique_waves(app, "/attr/child", batch, cfg.attribution_waves))
        finally:
            stats = sampler.stop()
        samples = stats.attribution_samples
        rows = (
            AttributionRow("uvloop async", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}async_"))),
            AttributionRow("uvloop sync", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}sync_"))),
            AttributionRow("uvloop child", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}child_"))),
        )
        return UvloopReport(True, f"uvloop {_dist_version('uvloop')}", probe, rows)
    finally:
        loop.close()
        handle.uninstall_capture()


def run_attribution(cfg: ProfileConfig) -> AttributionReport:
    """Measure attribution across async, sync, child-task, background-task, and outside workloads plus uvloop."""
    async_batch, sync_batch, child_batch, bg_batch = 6, 6, 4, 4
    counts = (
        async_batch * cfg.attribution_waves,
        sync_batch * cfg.attribution_waves,
        child_batch * cfg.attribution_waves,
        bg_batch * cfg.attribution_waves,
    )
    ground_truth: dict[str, str] = {}
    app, handle = _build_attribution_app(ground_truth, cfg.attribution_slices, cfg.attribution_slice_ms, counts)
    loop = asyncio.new_event_loop()
    stop_outside = threading.Event()
    outside_worker = _make_outside_gt_worker(f"{GT_PREFIX}outside_0", stop_outside)
    outside_thread = threading.Thread(target=outside_worker, name="outside-control", daemon=True)
    try:
        for warmup_path in ("/attr/async/-1", "/attr/sync/-1", "/attr/child/-1", "/attr/bg/-1"):
            loop.run_until_complete(app(_make_scope(warmup_path), _receive_empty, _send_noop))
        stdlib_probe = _probe_cross_thread_current_task(loop)

        outside_thread.start()
        sampler = StackSampler(0.010, loop=loop, loop_tid=threading.get_ident(), record_attribution=True)
        sampler.start()
        try:
            loop.run_until_complete(_drive_unique_waves(app, "/attr/async", async_batch, cfg.attribution_waves))
            loop.run_until_complete(_drive_unique_waves(app, "/attr/sync", sync_batch, cfg.attribution_waves))
            loop.run_until_complete(_drive_unique_waves(app, "/attr/child", child_batch, cfg.attribution_waves))
            loop.run_until_complete(_drive_unique_waves(app, "/attr/bg", bg_batch, cfg.attribution_waves))
        finally:
            stats = sampler.stop()
    finally:
        stop_outside.set()
        outside_thread.join(timeout=2.0)
        loop.close()
        handle.uninstall_capture()

    samples = stats.attribution_samples
    rows = (
        AttributionRow("async endpoint", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}async_"))),
        AttributionRow("sync endpoint", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}sync_"))),
        AttributionRow("async child task", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}child_"))),
        AttributionRow("background task", *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}bg_"))),
        AttributionRow(
            "outside request",
            *_counts(evaluate_attribution(samples, ground_truth, f"{GT_PREFIX}outside_", expect_outside=True)),
        ),
    )
    return AttributionReport(rows=rows, stdlib_cross_thread=stdlib_probe, uvloop=_check_uvloop(cfg))


def _counts(row: AttributionRow) -> tuple[int, int, int, int]:
    return row.total, row.right, row.wrong, row.unknown


def version_matrix_commands() -> tuple[tuple[str, str], ...]:
    """Exact commands for the required Python, AnyIO, Starlette, and uvloop combinations."""
    script = "scripts/dev/profile_stack_sampler.py --step attribution"
    base = "uv run --isolated --no-dev --extra fastapi"
    low = f'{base} --with "anyio>=3.6.2" --resolution lowest-direct'
    high = f"{base} --resolution highest"
    return (
        ("Python 3.12, oldest anyio + Starlette", f"{low} --python 3.12 python {script}"),
        ("Python 3.12, newest anyio + Starlette", f"{high} --python 3.12 python {script}"),
        ("Python 3.13, oldest anyio + Starlette", f"{low} --python 3.13 python {script}"),
        ("Python 3.13, newest anyio + Starlette", f"{high} --python 3.13 python {script}"),
        ("Python 3.14, oldest anyio + Starlette", f"{low} --python 3.14 python {script}"),
        ("Python 3.14, newest anyio + Starlette", f"{high} --python 3.14 python {script}"),
        ("Linux + uvloop (Python 3.13)", f"{base} --with uvloop --python 3.13 python {script}"),
    )


# ---------------------------------------------------------------------------
# 3. Waiting or working (idle frame list recognition)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IdleRow:
    scenario: str
    available: bool
    samples: int
    idle_recognised: int
    top_frame: str

    @property
    def share_pct(self) -> float:
        return (self.idle_recognised / self.samples * 100.0) if self.samples else 0.0


def _sample_single_thread(
    scenario: str,
    target_fn: Callable[[threading.Event, threading.Event, list[Callable[[], Any]]], None],
    duration_s: float,
) -> IdleRow:
    entered = threading.Event()
    stop = threading.Event()
    tid_box: list[int] = []
    wakers: list[Callable[[], Any]] = []

    def _wrapper() -> None:
        tid_box.append(threading.get_ident())
        target_fn(entered, stop, wakers)

    thread = threading.Thread(target=_wrapper, name=f"idle-{scenario}", daemon=True)
    thread.start()
    entered.wait(timeout=2.0)
    time.sleep(0.025)
    sampler = StackSampler(0.010, target_tids={tid_box[0]}, record_top_frames=True)
    sampler.start()
    try:
        time.sleep(duration_s)
    finally:
        stats = sampler.stop()
        stop.set()
        for wake in wakers:
            with contextlib.suppress(Exception):
                wake()
        thread.join(timeout=2.0)
    top = "none"
    if stats.top_frames:
        best = max(stats.top_frames.items(), key=lambda pair: pair[1])[0]
        top = f"{best[0]}.{best[1]}"
    return IdleRow(scenario, True, stats.total_samples, stats.idle_samples, top)


def _wait_selector(
    selector_cls: type[selectors.BaseSelector],
    entered: threading.Event,
    stop: threading.Event,
    wakers: list[Callable[[], Any]],
) -> None:
    sock_a, sock_b = socket.socketpair()
    sel = selector_cls()
    sel.register(sock_a, selectors.EVENT_READ)
    wakers.append(lambda: sock_b.send(b"x"))
    try:
        entered.set()
        while not stop.is_set():
            sel.select(timeout=2.0)
    finally:
        sel.close()
        sock_a.close()
        sock_b.close()


def _wait_select(entered: threading.Event, stop: threading.Event, wakers: list[Callable[[], Any]]) -> None:
    _wait_selector(selectors.SelectSelector, entered, stop, wakers)


def _wait_epoll(entered: threading.Event, stop: threading.Event, wakers: list[Callable[[], Any]]) -> None:
    epoll_cls = getattr(selectors, "EpollSelector", None)
    if epoll_cls is None:
        entered.set()
        return
    _wait_selector(epoll_cls, entered, stop, wakers)


def _wait_proactor(entered: threading.Event, stop: threading.Event, wakers: list[Callable[[], Any]]) -> None:
    loop = asyncio.new_event_loop()
    try:

        async def _idle() -> None:
            done = asyncio.Event()
            wakers.append(lambda: loop.call_soon_threadsafe(done.set))
            entered.set()
            while not stop.is_set() and not done.is_set():
                await done.wait()

        loop.run_until_complete(_idle())
    finally:
        loop.close()


def _wait_queue(entered: threading.Event, stop: threading.Event, wakers: list[Callable[[], Any]]) -> None:
    q: queue.Queue[int] = queue.Queue()
    wakers.append(lambda: q.put(0))
    entered.set()
    while not stop.is_set():
        with contextlib.suppress(queue.Empty):
            q.get(timeout=2.0)


def _wait_condition(entered: threading.Event, stop: threading.Event, wakers: list[Callable[[], Any]]) -> None:
    cond = threading.Condition()

    def _wake() -> None:
        with cond:
            cond.notify_all()

    wakers.append(_wake)
    entered.set()
    with cond:
        while not stop.is_set():
            cond.wait(timeout=2.0)


def _busy_control(entered: threading.Event, stop: threading.Event, _wakers: list[Callable[[], Any]]) -> None:
    entered.set()
    acc = 0
    while not stop.is_set():
        acc ^= _cpu_leaf(1_000)


def run_idle_check(cfg: ProfileConfig) -> list[IdleRow]:
    """Measure the share of idle samples recognised by ``IDLE_FRAMES`` alongside a working control."""
    rows: list[IdleRow] = [_sample_single_thread("select", _wait_select, cfg.idle_duration_s)]
    if hasattr(selectors, "EpollSelector"):
        rows.append(_sample_single_thread("epoll", _wait_epoll, cfg.idle_duration_s))
    else:
        rows.append(IdleRow("epoll", False, 0, 0, f"not available (platform={sys.platform})"))
    if sys.platform == "win32":
        rows.append(_sample_single_thread("proactor (win32)", _wait_proactor, cfg.idle_duration_s))
    rows.append(_sample_single_thread("Queue.get", _wait_queue, cfg.idle_duration_s))
    rows.append(_sample_single_thread("Condition.wait", _wait_condition, cfg.idle_duration_s))
    rows.append(_sample_single_thread("working (control)", _busy_control, cfg.idle_duration_s))
    return rows


# ---------------------------------------------------------------------------
# 4. Sustained thread churn, errors, and memory held through frames
# ---------------------------------------------------------------------------


class _FrameCanary:
    """Object held solely in a worker thread's local variable to detect retained frames."""

    def __init__(self, size: int = 4096) -> None:
        self.payload = bytearray(size)


@dataclass(frozen=True)
class ChurnReport:
    duration_s: float
    threads_spawned: int
    samples_taken: int
    canary_frames_sampled: int
    sampler_errors: int
    error_samples: tuple[str, ...]
    canaries_created: int
    canaries_alive_mid: int
    canaries_alive_end: int
    frames_retained_by_sampler: int
    mem_start_kib: float
    mem_mid_kib: float
    mem_end_kib: float
    mem_peak_kib: float


def _churn_cpu_work(iters: int) -> int:
    total = 0
    for i in range(iters):
        total = (total * 31 + i) & 0xFFFF_FFFF
    return total


def _run_churn_wave(count: int, registry: weakref.WeakSet[_FrameCanary]) -> int:
    def _short_thread() -> int:
        canary = _FrameCanary(4096)
        registry.add(canary)
        return _churn_cpu_work(1_200) + len(canary.payload)

    threads = [threading.Thread(target=_short_thread, name="churn-leaf", daemon=True) for _ in range(count)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=2.0)
    return count


def run_thread_churn(cfg: ProfileConfig) -> ChurnReport:
    """Run the 10 ms sampler under sustained thread churn and verify no frames or memory leak."""
    # Resolve optional carrier imports before starting tracemalloc so one-time module loads are not charged to churn.
    sampler = StackSampler(0.010, record_top_frames=True)
    gc.collect()
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        return _execute_churn(cfg, sampler)
    finally:
        if not was_tracing:
            tracemalloc.stop()


def _execute_churn(cfg: ProfileConfig, sampler: StackSampler) -> ChurnReport:
    canaries: weakref.WeakSet[_FrameCanary] = weakref.WeakSet()
    # Warm up one wave before baseline memory reading.
    _run_churn_wave(cfg.churn_workers, canaries)
    gc.collect()
    start_cur, _ = tracemalloc.get_traced_memory()

    sampler.start()
    started = time.perf_counter()
    midpoint = started + cfg.churn_seconds / 2.0
    deadline = started + cfg.churn_seconds
    threads_spawned = 0
    mid_captured = False
    canaries_alive_mid = 0
    mem_mid = start_cur
    try:
        while time.perf_counter() < deadline:
            threads_spawned += _run_churn_wave(cfg.churn_workers, canaries)
            if not mid_captured and time.perf_counter() >= midpoint:
                gc.collect()
                canaries_alive_mid = len(canaries)
                mem_mid, _ = tracemalloc.get_traced_memory()
                mid_captured = True
    finally:
        stats = sampler.stop()

    elapsed = time.perf_counter() - started
    gc.collect()
    canaries_alive_end = len(canaries)
    end_cur, peak_bytes = tracemalloc.get_traced_memory()
    frames_retained = retained_frame_count(sampler)
    canary_sampled = sum(count for (_mod, qual), count in stats.top_frames.items() if qual == "_churn_cpu_work")
    return ChurnReport(
        duration_s=elapsed,
        threads_spawned=threads_spawned,
        samples_taken=stats.total_samples,
        canary_frames_sampled=canary_sampled,
        sampler_errors=stats.error_count,
        error_samples=stats.error_samples,
        canaries_created=threads_spawned,
        canaries_alive_mid=canaries_alive_mid,
        canaries_alive_end=canaries_alive_end,
        frames_retained_by_sampler=frames_retained,
        mem_start_kib=start_cur / 1024.0,
        mem_mid_kib=mem_mid / 1024.0,
        mem_end_kib=end_cur / 1024.0,
        mem_peak_kib=peak_bytes / 1024.0,
    )


# ---------------------------------------------------------------------------
# Report formatting and CLI
# ---------------------------------------------------------------------------


def _print_header(versions: dict[str, str], cfg: ProfileConfig) -> None:
    print(
        f"Python {versions['python']} ({versions['platform']}) | "
        f"sharpit {versions['sharpit']} | fastapi {versions['fastapi']} | "
        f"starlette {versions['starlette']} | anyio {versions['anyio']} | "
        f"uvloop {versions['uvloop']}"
    )
    mode_desc = f"planted=+{cfg.planted_slowdown_pct:.0f}% work" if cfg.planted_slowdown_pct > 0 else "sampler"
    print(
        f"Config: throughput_rounds={cfg.throughput_rounds} (warmup={cfg.warmup_rounds} discarded), "
        f"periods={cfg.periods_ms} ms, min_ticks={cfg.min_ticks_per_wave}, "
        f"gc_between_waves={cfg.gc_between_waves}, mode={mode_desc}, churn={cfg.churn_seconds:.1f} s"
    )


def _print_tick_cost(rows: Sequence[ThroughputRow]) -> None:
    sampler_rows = [r for r in rows if r.period_ms is not None]
    if not sampler_rows:
        return
    print("\nSampler own tick cost (supporting, not the decision):")
    header = (
        f"{'Workload':<16} {'Period':>7} {'Ticks':>7} {'Mean ms':>9} {'p95 ms':>9} {'Mean share':>11} {'p95 share':>10}"
    )
    print(header)
    print("-" * len(header))
    for row in sampler_rows:
        print(
            f"{row.workload:<16} {f'{row.period_ms} ms':>7} {row.tick_count:>7d} "
            f"{row.tick_mean_ms:>9.3f} {row.tick_p95_ms:>9.3f} "
            f"{row.tick_mean_share_pct:>10.2f}% {row.tick_p95_share_pct:>9.2f}%"
        )


def _print_planted_verdict(rows: Sequence[ThroughputRow], planted_pct: float) -> None:
    expected_loss = (1.0 - 1.0 / (1.0 + planted_pct / 100.0)) * 100.0
    planted_rows = [r for r in rows if r.mode.startswith("planted ")]
    if not planted_rows:
        return
    print(
        f"\nPlanted +{planted_pct:.0f}% self-check (expected throughput loss ~{expected_loss:.2f}% "
        f"for +{planted_pct:.0f}% work):"
    )
    all_resolved = True
    for row in planted_rows:
        excludes_zero = row.ci_low_pct > 0.0
        contains_expected = row.ci_low_pct <= expected_loss <= row.ci_high_pct
        contains_five = row.ci_low_pct <= planted_pct <= row.ci_high_pct
        ok = excludes_zero and (contains_expected or contains_five)
        all_resolved = all_resolved and ok
        status = "PASS" if ok else "NOT RESOLVED"
        print(
            f"  {row.workload:<16} med={row.median_loss_pct:+.2f}% "
            f"CI=[{row.ci_low_pct:+.2f}%, {row.ci_high_pct:+.2f}%] "
            f"excludes_0={excludes_zero} contains_~5%={contains_expected or contains_five} -> {status}"
        )
    overall = "PASS" if all_resolved else "NOT RESOLVED (measurement did not cleanly resolve planted slowdown)"
    print(f"Planted +{planted_pct:.0f}% self-check: {overall}")


def _print_throughput(rows: list[ThroughputRow], cfg: ProfileConfig, elapsed_s: float) -> None:
    print(
        "\n=== 1. Paired throughput (interleaved A/A + modes; ABBA/BAAB sandwiches; "
        f"95% CI from {BOOTSTRAP_RESAMPLES} bootstrap resamples, seed={BOOTSTRAP_SEED}) ==="
    )
    header = (
        f"{'Workload':<16} {'Mode':<15} {'Rnd':>3} {'A med':>8} {'B med':>8} "
        f"{'Med loss':>9} {'95% CI':>19} {'+-HW':>7} {'Spread':>8} {'MinTk':>6} {'Act/Tot':>11}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        samples = f"{row.active_samples}/{row.total_samples}"
        ci_text = f"[{row.ci_low_pct:+6.2f}%, {row.ci_high_pct:+6.2f}%]"
        min_tk = str(row.min_ticks_per_wave) if row.period_ms is not None else "n/a"
        print(
            f"{row.workload:<16} {row.mode:<15} {row.rounds:>3d} "
            f"{row.a_median:>8.1f} {row.b_median:>8.1f} "
            f"{row.median_loss_pct:>+8.2f}% {ci_text:>19} "
            f"{row.ci_half_width_pct:>6.2f}% {row.spread_pct:>7.2f}% {min_tk:>6} {samples:>11}"
        )
    print(
        "Units: req/s (endpoints) or ops/s (40 busy threads); positive loss % means B is slower; "
        "Spread = max - min paired round loss; MinTk = minimum sampler ticks in any wave."
    )
    controls = [r for r in rows if r.mode == "A/A off vs off"]
    parts = [
        f"{r.workload}: med={r.median_loss_pct:+.2f}% "
        f"CI=[{r.ci_low_pct:+.2f}%, {r.ci_high_pct:+.2f}%] +-hw={r.ci_half_width_pct:.2f}% "
        f"spread={r.spread_pct:.2f}%"
        for r in controls
    ]
    print("A/A control (a difference smaller than this is no result): " + "; ".join(parts) + ".")
    if cfg.min_ticks_per_wave > 0:
        short_rows = [r for r in rows if r.period_ms is not None and r.min_ticks_per_wave < cfg.min_ticks_per_wave]
        if short_rows:
            desc = ", ".join(f"{r.workload} {r.mode} (min={r.min_ticks_per_wave})" for r in short_rows)
            print(f"WARNING: wave held fewer than {cfg.min_ticks_per_wave} ticks on: {desc}.")
    _print_tick_cost(rows)
    if cfg.planted_slowdown_pct > 0.0:
        _print_planted_verdict(rows, cfg.planted_slowdown_pct)
    max_hw = max((r.ci_half_width_pct for r in rows), default=0.0)
    per_round_s = elapsed_s / max(1, cfg.throughput_rounds)
    print(
        f"\nThroughput runtime: {elapsed_s:.1f} s ({elapsed_s / 60.0:.2f} min, ~{per_round_s:.1f} s/round); "
        f"max 95% CI half-width={max_hw:.2f}% (target: <= 1.00% in <= 20.0 min at 50 ms across 3 workloads)."
    )
    rounds_hint = cfg.throughput_rounds if cfg.min_ticks_per_wave > 0 else DEFAULT_CONFIG.throughput_rounds
    print(
        "Planted +5% self-check command: "
        f"python scripts/dev/profile_stack_sampler.py --step throughput "
        f"--period-ms {max(cfg.periods_ms)} --rounds {rounds_hint} --self-check-planted-5"
    )


def _print_attribution(report: AttributionReport, versions: dict[str, str]) -> None:
    print("\n=== 2. Request attribution against function-name ground truth (10 ms sampler) ===")
    print(
        f"Measured environment: Python {versions['python']}, starlette {versions['starlette']}, "
        f"anyio {versions['anyio']}, fastapi {versions['fastapi']}"
    )
    header = f"{'Category':<18} {'Total':>7} {'Right':>7} {'Wrong':>7} {'Unknown':>8} {'Right %':>9}"
    print(header)
    print("-" * len(header))
    for row in report.rows:
        print(
            f"{row.category:<18} {row.total:>7d} {row.right:>7d} {row.wrong:>7d} "
            f"{row.unknown:>8d} {row.right_pct:>8.2f}%"
        )
    print(
        f"Cross-thread asyncio.current_task(loop) [stdlib control]: "
        f"ok={report.stdlib_cross_thread.ok} ({report.stdlib_cross_thread.detail})"
    )
    if report.uvloop.available and report.uvloop.cross_thread is not None:
        print(
            f"uvloop ({report.uvloop.detail}): cross-thread asyncio.current_task(loop)="
            f"{report.uvloop.cross_thread.ok} ({report.uvloop.cross_thread.detail})"
        )
        for row in report.uvloop.rows:
            print(
                f"  {row.category:<16} {row.total:>7d} {row.right:>7d} {row.wrong:>7d} "
                f"{row.unknown:>8d} {row.right_pct:>8.2f}%"
            )
    else:
        print(f"uvloop: {report.uvloop.detail}")

    print("\nInternal names read by the sampler:")
    for symbol, kind, purpose in INTERNAL_NAMES_READ:
        print(f"  - {symbol} [{kind}]: {purpose}")

    print("\nVersion matrix (other combinations: not measured):")
    for label, cmd in version_matrix_commands():
        print(f"  - {label:<40} | not measured | {cmd}")


def _print_idle(rows: list[IdleRow]) -> None:
    print("\n=== 3. Waiting vs working frame list recognition (10 ms sampler) ===")
    header = f"{'Scenario':<20} {'Samples':>8} {'Idle':>8} {'Share':>9} {'Most common top frame'}"
    print(header)
    print("-" * (len(header) + 16))
    for row in rows:
        if not row.available:
            print(f"{row.scenario:<20} {'n/a':>8} {'n/a':>8} {'n/a':>9} {row.top_frame}")
        else:
            print(
                f"{row.scenario:<20} {row.samples:>8d} {row.idle_recognised:>8d} {row.share_pct:>8.2f}% {row.top_frame}"
            )


def _print_churn(report: ChurnReport) -> None:
    print("\n=== 4. Thread churn stability and frame memory retention (10 ms sampler) ===")
    delta_kib = report.mem_end_kib - report.mem_start_kib
    print(
        f"Duration: {report.duration_s:.2f} s | Threads spawned: {report.threads_spawned} | "
        f"Samples: {report.samples_taken} (canary frames sampled: {report.canary_frames_sampled}) | "
        f"Sampler errors: {report.sampler_errors}"
    )
    if report.error_samples:
        print("First errors: " + "; ".join(report.error_samples))
    print(
        f"Frame canaries (4 KiB local each): created={report.canaries_created}, "
        f"alive_mid={report.canaries_alive_mid}, alive_end={report.canaries_alive_end} | "
        f"Frames reachable from sampler: {report.frames_retained_by_sampler}"
    )
    print(
        f"Traced memory: start={report.mem_start_kib:.1f} KiB, mid={report.mem_mid_kib:.1f} KiB, "
        f"end={report.mem_end_kib:.1f} KiB (delta {delta_kib:+.1f} KiB), peak={report.mem_peak_kib:.1f} KiB"
    )


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"expected positive integer, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="run a short proof pass in under 20 s")
    parser.add_argument(
        "--step",
        choices=("all", "throughput", "attribution", "idle", "churn"),
        default="all",
        help="run only one step (default: all)",
    )
    parser.add_argument(
        "--period-ms",
        action="append",
        type=_positive_int,
        dest="periods_ms",
        metavar="MS",
        help="sampling period in milliseconds for throughput step (repeatable; default: 10 20 50)",
    )
    parser.add_argument(
        "--rounds",
        type=_positive_int,
        default=None,
        metavar="N",
        help="number of interleaved rounds for throughput step",
    )
    parser.add_argument(
        "--self-check-planted-5",
        action="store_true",
        default=False,
        help=argparse.SUPPRESS,
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    raw_periods: list[int] | None = args.periods_ms
    args.periods_ms = tuple(dict.fromkeys(raw_periods)) if raw_periods else SAMPLE_PERIODS_MS
    return args


def _apply_cli_overrides(cfg: ProfileConfig, args: argparse.Namespace) -> ProfileConfig:
    rounds = args.rounds if args.rounds is not None else cfg.throughput_rounds
    planted = PLANTED_EXTRA_WORK_PCT if args.self_check_planted_5 else 0.0
    return replace(
        cfg,
        throughput_rounds=rounds,
        periods_ms=args.periods_ms,
        planted_slowdown_pct=planted,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure") and (sys.stdout.encoding or "").lower() not in ("utf-8", "utf8"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    base_cfg = QUICK_CONFIG if args.quick else DEFAULT_CONFIG
    cfg = _apply_cli_overrides(base_cfg, args)
    versions = environment_versions()
    started = time.perf_counter()
    _print_header(versions, cfg)

    if args.step in ("all", "throughput"):
        t_step = time.perf_counter()
        rows = run_throughput(cfg)
        _print_throughput(rows, cfg, time.perf_counter() - t_step)
    if args.step in ("all", "attribution"):
        _print_attribution(run_attribution(cfg), versions)
    if args.step in ("all", "idle"):
        _print_idle(run_idle_check(cfg))
    if args.step in ("all", "churn"):
        _print_churn(run_thread_churn(cfg))

    print(f"\nElapsed: {time.perf_counter() - started:.1f} s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
