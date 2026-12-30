"""CPU-time linearity gate: each doubling must cost less than 3 times the last, and the largest size under a second.

Measures CPU time (``time.process_time``), which a busy machine does not inflate: the minimum of a few repeats with GC
disabled, re-measured when a step fails, with a floor under millisecond noise.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable
from contextvars import ContextVar

Entry = Callable[[str], object]
REPEATS = 3
ATTEMPTS = 3
MAX_STEP = 3
MAX_SECONDS = 1
MIN_SAMPLE_SECONDS = 0.05
FLOOR_SECONDS = 0.001  # below this a ratio is scheduler noise
_SAMPLE_SECONDS: ContextVar[float] = ContextVar("sharpit_scaling_sample_seconds", default=MIN_SAMPLE_SECONDS)


def _seconds(entry: Entry, text: str) -> float:
    window = _SAMPLE_SECONDS.get()
    best = float("inf")
    for repeat in range(REPEATS):
        runs = 0
        started = time.process_time()
        while (spent := time.process_time() - started) < window:  # the clock ticks every 15.6 ms on Windows
            runs += 1
            entry(f"{text} {repeat} {runs}")  # unique: past a caller's cache (such as the SQL normaliser's)
        best = min(best, spent / runs)
    return best


def _step(
    entry_at: Callable[[int], Entry], make: Callable[[int], str], size: int, half: float | None = None
) -> tuple[float, float]:
    """Return the minimum ratio and full-size sample; ``half`` reuses the prior step's full-size sample."""
    half_entry, full_entry = entry_at(size // 2), entry_at(size)
    step = float("inf")
    minimum_full = float("inf")
    for attempt in range(ATTEMPTS):
        token = _SAMPLE_SECONDS.set(MIN_SAMPLE_SECONDS * (attempt + 1))
        try:
            half_seconds = half if attempt == 0 and half is not None else _seconds(half_entry, make(size // 2))
            full = _seconds(full_entry, make(size))
        finally:
            _SAMPLE_SECONDS.reset(token)
        minimum_full = min(minimum_full, full)
        step = min(step, (full + FLOOR_SECONDS) / (half_seconds + FLOOR_SECONDS))
        if step < MAX_STEP:
            break
    return step, minimum_full


def assert_linear(entry_at: Callable[[int], Entry], make: Callable[[int], str], sizes: tuple[int, ...]) -> None:
    assert sizes, "sizes must not be empty"
    gc_was_on = gc.isenabled()
    gc.disable()
    try:
        half = None
        previous_size = 0
        largest = 0.0
        for size in sizes:  # smallest first: a quadratic pass fails before it runs into the test timeout
            step, largest = _step(entry_at, make, size, half if size // 2 == previous_size else None)
            half = largest
            previous_size = size
            assert step < MAX_STEP, f"{size} chars cost {step:.1f}x the half size"
    finally:
        if gc_was_on:
            gc.enable()
    assert largest < MAX_SECONDS
