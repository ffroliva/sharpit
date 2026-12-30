"""Garbage collections that held the process for 1 ms or more, and the requests they overlapped.

The interpreter calls ``_on_collection`` before and after every collection, at any point of the host's code: also while
the journal's own lock is held. So the callback takes no lock, writes no journal, creates no object the collector tracks
and never raises. It writes integers into a fixed ring; the end of the next recorded request reads the ring.

A pause is the time between the two calls. A finalizer the collection runs may let another thread run meanwhile, so a
request can overlap a pause without having stood still for all of it.
"""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
from array import array
from collections.abc import Callable, Iterator
from time import perf_counter_ns
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import RuntimeJournal

SOURCE = "gc"
THRESHOLD_NS = 1_000_000  # a shorter collection is only counted: a busy process runs hundreds of 0.05 ms
CAPACITY = 256  # pauses kept until a request ends, so also the most one request is charged with
# keys of the ``http`` event, written once here; absent on a request nothing measured
PAUSES = "gcPauses"
PAUSE_NANOS = "gcPauseNanos"
OLDEST_GENERATION = "gcOldestGeneration"
TRUNCATED = "gcPausesTruncated"
NOT_ASSESSED = "Garbage-collection pauses are not assessed on a free-threaded Python build."
NOT_MEASURED = (
    "Garbage-collection pauses are not measured now: recording is suspended or shut down, or the application took "
    "sharpit's function out of gc.callbacks."
)

_FIELDS = 4  # generation, start, duration, shorter collections since the pause before
_SLOTS = CAPACITY + 1  # one to spare: a pause is written over one that no reader asks for any more
_ring = array("q", bytes(8 * _FIELDS * _SLOTS))
_recorded = 0  # pauses ever written; the next one goes to ``_recorded % _SLOTS``
_shorter = 0  # collections under the threshold since the last pause
_started = 0  # the running collection's start, 0 for none
_ended = 0  # the end of the last pause written: most requests start after it and need not read the ring
DETACH_WAIT_SECONDS = 1.0
_armed: set[GcPauses] = set()  # one callback serves every application of the process
_lock = threading.RLock()  # guards ``_armed`` and the callback's registration; the callback never takes it


def _after_fork_child() -> None:
    for pauses in _armed:
        pauses._publishing = threading.Lock()  # pyright: ignore[reportPrivateUsage]
    _lock.release()


if hasattr(os, "register_at_fork"):  # a child forked while another thread holds a lock would wait for ever
    _register_at_fork = cast("Callable[..., None]", getattr(os, "register_at_fork", None))
    _register_at_fork(before=_lock.acquire, after_in_parent=_lock.release, after_in_child=_after_fork_child)


def _on_collection(phase: str, info: dict[str, int]) -> None:
    global _ended, _recorded, _shorter, _started  # noqa: PLW0603 - integers only: this must create nothing the collector tracks
    try:
        now = perf_counter_ns()
        if phase == "start":
            _started = now
            return
        started = _started
        _started = 0
        if not started:  # the callback arrived while this collection ran
            return
        if now - started < THRESHOLD_NS:
            _shorter += 1
            return
        at = _recorded % _SLOTS * _FIELDS
        _ring[at] = info["generation"]
        _ring[at + 1] = started
        _ring[at + 2] = now - started
        _ring[at + 3] = _shorter
        _shorter = 0
        _ended = now
        _recorded += 1  # last: a reader never sees a slot that is half written
    except Exception:  # noqa: BLE001 - the interpreter would report it as unraisable in the middle of the host's code
        return


def free_threaded() -> bool:
    """Collections there stop and restart the threads in a way this measurement was not checked against."""
    return not getattr(sys, "_is_gil_enabled", lambda: True)()


def installed() -> bool:
    return _on_collection in gc.callbacks


def _latest() -> Iterator[tuple[int, int, int, int, int]]:
    """``(number, generation, start, duration, shorter)``, newest first, without a pause overwritten meanwhile."""
    for number in range(_recorded - 1, max(_recorded - CAPACITY, 0) - 1, -1):
        at = number % _SLOTS * _FIELDS
        generation, started, duration, shorter = _ring[at : at + _FIELDS]
        if _recorded - number > CAPACITY:
            return
        yield number, generation, started, duration, shorter


class GcPauses:
    """One application's view of the ring: since when it measures, and what it has published."""

    def __init__(self) -> None:
        self._since: int | None = None  # None while recording is suspended or the application is shut down
        self._next = 0  # the first pause not yet published
        self._publishing = threading.Lock()

    def attach(self) -> Callable[[], None] | None:
        global _started  # noqa: PLW0603 - the start of a collection no callback saw the end of
        if free_threaded():
            return None
        with _lock:
            if not installed():
                _started = 0
                gc.callbacks.append(_on_collection)
            _armed.add(self)
            self._next = _recorded
            self._since = perf_counter_ns()
        return self.detach

    def detach(self) -> None:
        with _lock:
            self._since = None
        # Let a running publish end; not for ever: a signal handler can detach on the publishing thread itself.
        if self._publishing.acquire(timeout=DETACH_WAIT_SECONDS):
            self._publishing.release()
        with _lock:
            if self._since is None:
                _armed.discard(self)
                if not _armed and installed():
                    gc.callbacks.remove(_on_collection)

    def measuring(self) -> bool:
        return self._since is not None and installed()

    def charge(self, event: dict[str, str | int | bool | None]) -> None:
        """Add to a finished request's ``http`` event every pause that overlapped it. The keys stay absent, which is
        "not measured", for a request that began before the callback was there."""
        start, duration = event["startNanos"], event["durationNanos"]
        since = self._since
        if since is None or type(start) is not int or type(duration) is not int or start < since or not installed():
            return
        if _ended <= start:
            event[PAUSES] = 0
            return
        count = nanos = oldest = 0
        earliest = 0
        for number, generation, started, length, _ in _latest():
            earliest = number
            if started + length <= start:
                break
            if started < start + duration:
                count += 1
                nanos += min(started + length, start + duration) - max(started, start)
                oldest = max(oldest, generation)
        else:  # every pause kept is later than the request's start: an older one may have been overwritten
            if earliest > 0:
                event[TRUNCATED] = True
        event[PAUSES] = count
        if count:
            event[PAUSE_NANOS] = nanos
            event[OLDEST_GENERATION] = oldest

    def _is_armed(self) -> bool:
        return self._since is not None

    def publish(self, journal: RuntimeJournal) -> None:
        """Hand the pauses since the last call to ``journal``, oldest first. They belong to no request."""
        if self._since is None or self._next == _recorded or not self._publishing.acquire(blocking=False):
            return
        try:
            if not self._is_armed():
                return
            first, self._next = self._next, _recorded
            pending = [pause for pause in _latest() if first <= pause[0] < self._next]
            if lost := self._next - first - len(pending):
                journal.count_dropped(SOURCE, lost)
            offset = time.time_ns() - perf_counter_ns()
            for _, generation, started, duration, shorter in reversed(pending):
                if not self._is_armed():
                    return
                journal.offer_flat(
                    {
                        "source": SOURCE,
                        "epochMillis": (started + offset) // 1_000_000,
                        "durationNanos": duration,
                        "startNanos": started,
                        "generation": generation,
                        "shorterCollections": shorter,
                    },
                    started=0,
                )
        finally:
            self._publishing.release()
