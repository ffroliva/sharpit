"""The one stack-sampling session of the process (BootUI ``JfrProfiler``), which runs only when it is started.

The sampler is a daemon thread. It ends at the session's limit, when it is stopped, when a reading raises, before the
interpreter exits, and in a forked child it does not exist: threads are not copied, and the hook below forgets the rest.
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples

PERIOD_SECONDS = 0.05  # between two readings; docs/development/overhead-budgets.md has the measured cost
MAX_SHARE = 0.03  # of one processor: with hundreds of threads the readings come less often instead
STOP_WAIT = 30.0  # JfrProfiler.STOP_WAIT
THREAD_NAME = "sharpit-stack-sampler"
IDLE, RUNNING, COMPLETED, FAILED = "IDLE", "RUNNING", "COMPLETED", "FAILED"
FREE_THREADED = "Stack samples are not read on a free-threaded Python build."
NO_FRAMES = "This Python has no sys._current_frames, which the stack sampler reads."


@dataclass(frozen=True)
class Session:
    """``JfrProfiler.Snapshot`` without its analysis; times in epoch milliseconds."""

    state: str = IDLE
    reason: str | None = None
    owner: str | None = None  # the ``context_id`` of the application that started it
    started_at: int | None = None
    ends_at: int | None = None
    finished_at: int | None = None


@dataclass
class _Run:
    samples: StackSamples
    completed: Callable[[Session], None]
    began: float
    deadline: float
    stopped: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread = field(init=False)


def unavailable_reason() -> str | None:
    """Why this Python cannot be sampled, or ``None`` when it can."""
    if not hasattr(sys, "_current_frames"):
        return NO_FRAMES
    return None if getattr(sys, "_is_gil_enabled", lambda: True)() else FREE_THREADED


def _now() -> int:
    return time.time_ns() // 1_000_000


class StackSampler:
    """At most one session at a time. ``clock`` counts seconds and decides when the session's time is over; ``used``
    counts the processor seconds of the sampler's own thread."""

    def __init__(
        self,
        period: float = PERIOD_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        used: Callable[[], float] = time.thread_time,
    ) -> None:
        self.period = period
        self._used = used
        self._clock = clock
        self.forget()

    def forget(self) -> None:
        """Start over, in a forked child: its parent's thread is not here, and may have held the lock."""
        self._lock = threading.Lock()
        self._session = Session()
        self._run: _Run | None = None

    def session(self) -> Session:
        return self._session

    def start(self, seconds: float, samples: StackSamples, completed: Callable[[Session], None]) -> Session:
        """Start a session that ends by itself after ``seconds``, or join the running one. ``completed`` is called on
        the sampler's thread with the finished session, before anyone sees it as completed."""
        with self._lock:
            if self._session.state == RUNNING:
                return self._session
            started = _now()
            self._session = Session(RUNNING, None, samples.context_id, started, started + round(seconds * 1000))
            began = self._clock()
            run = self._run = _Run(samples, completed, began, began + seconds)
            run.thread = threading.Thread(target=self._sample, args=(run,), name=THREAD_NAME, daemon=True)
            try:
                run.thread.start()
            except RuntimeError as exc:  # no thread left, or the interpreter is exiting
                self._run = None
                reason = f"The stack sampler could not start: {type(exc).__name__}."
                self._session = replace(self._session, state=FAILED, reason=reason, finished_at=_now())
            return self._session

    def stop(self, owner: str | None = None) -> Session:
        """End the running session now and return it once its report is made; ``owner`` ends only its own."""
        with self._lock:
            run = self._run
            if run is None or owner not in (None, self._session.owner):
                return self._session
            run.stopped.set()
        run.thread.join(STOP_WAIT)
        return self._session

    def _sample(self, run: _Run) -> None:
        ended = replace(self._session, state=FAILED, reason="The stack sampler stopped.")
        try:
            while (left := run.deadline - (now := self._clock())) > 0:
                too_early = self._used() / MAX_SHARE - (now - run.began)
                if run.stopped.wait(min(max(self.period, too_early), left)):
                    break
                run.samples.tick()
            completed = replace(self._session, state=COMPLETED, finished_at=_now())
            run.completed(completed)
            ended = completed
        except Exception as exc:  # noqa: BLE001 - the type only: a message can hold a value of the host
            reason = f"The stack sampler stopped: {type(exc).__name__}."
            ended = replace(self._session, state=FAILED, reason=reason, finished_at=_now())
        finally:
            with self._lock:
                self._session, self._run = ended, None


SHARED = StackSampler()  # stacks are the process's, so one session runs in it at a time
atexit.register(SHARED.stop)
if (at_fork := getattr(os, "register_at_fork", None)) is not None:  # not on Windows
    at_fork(after_in_child=SHARED.forget)
