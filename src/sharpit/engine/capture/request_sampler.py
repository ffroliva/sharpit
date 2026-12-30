"""Decides which requests are recorded in full while many arrive (BootUI ``AdaptiveRequestSampler``,
``RequestSamplingSettings``).

At or below ``threshold_per_second`` requests in the last second every request is sampled. Above it a pacer lets
``target_per_second`` through, evenly over time, and each route keeps ``per_route_floor_per_second`` of its own, so a
flood of one route does not hide the others. Only counts are kept: no path, no method.

Deviations from BootUI:

- The path is cut to ``_MAX_CHARS`` characters before it is split; BootUI reads the whole text of its first 12 segments.
- The slot of a route comes from a random key of the sampler; BootUI's hash is the same in every process, so a client
  could choose paths that use up the floor of another route.
- A query string or a fragment is not cut off: an ASGI path has neither, and a ``?`` in it is a character of the path.
- The clocks and counts are plain integers instead of atomics. Below the threshold no lock is taken, so requests that
  start on several threads at once can count as fewer arrivals, never in ``sampled``; above it a lock guards the pacer.
"""

from __future__ import annotations

import itertools
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

SLOTS = 256
_SUB_WINDOWS = 4
_SECOND = 1_000_000_000
_SUB_WINDOW = _SECOND // _SUB_WINDOWS
_MAX_SEGMENTS = 12
_MAX_CHARS = 512  # 12 segments, each a UUID, and their slashes are 444
_BITS = 32  # a count is packed as ``window << _BITS | count``: one store replaces both
_COUNT = (1 << _BITS) - 1
_NEVER = -1 << _BITS  # no window yet, and a count of 0
_MIN_HEXADECIMAL = 8
# not ``looksLikeParameterSegment``: an API version (v1 to v99), or no decimal digit and not 8 and more characters of
# only hexadecimal digits and dashes. A digit of another script is text, as in BootUI
_LITERAL = re.compile(rf"(?![a-fA-F-]{{{_MIN_HEXADECIMAL},}}\Z)\D*+|[vV]\d{{1,2}}", re.ASCII)


@dataclass(frozen=True)
class SamplingSettings:
    threshold_per_second: int = 100
    target_per_second: int = 50
    per_route_floor_per_second: int = 5

    def __post_init__(self) -> None:
        threshold = max(1, self.threshold_per_second)
        target = max(1, min(self.target_per_second, threshold))
        object.__setattr__(self, "threshold_per_second", threshold)
        object.__setattr__(self, "target_per_second", target)
        object.__setattr__(self, "per_route_floor_per_second", max(0, min(self.per_route_floor_per_second, target)))


class _Tally:
    """A count that threads add to without a lock: ``add`` is one call into C. A read takes a number too, and leaves
    the numbers of the reads out."""

    def __init__(self) -> None:
        self.add = itertools.count().__next__
        self._reads = 0
        self._lock = threading.Lock()

    def value(self) -> int:
        with self._lock:
            total = self.add() - self._reads
            self._reads += 1
            return total


# As in BootUI, a window that is older than the held one, from a clock that went back, changes nothing and has no room.
def _bump(packed: int, window: int) -> int:
    held = packed >> _BITS
    if held == window:
        return packed + 1
    return (window << _BITS) + 1 if held < window else packed


def _count(packed: int, window: int) -> int:
    held = packed >> _BITS
    if held == window:
        return packed & _COUNT
    return 0 if held < window else _COUNT


def route_shape(path: str) -> str:
    """``path`` with its parameter-like segments replaced, so ``/owners/1`` and ``/owners/9999`` are one route."""
    segments = path[:_MAX_CHARS].split("/", _MAX_SEGMENTS + 1)[: _MAX_SEGMENTS + 1]  # the first is before the slash
    # a short word is no parameter: the comparison saves a pattern call for most segments
    return "/".join(
        [s if s.isalpha() and len(s) < _MIN_HEXADECIMAL or _LITERAL.fullmatch(s) else "{}" for s in segments if s]
    )


class RequestSampler:
    def __init__(self, settings: SamplingSettings, clock: Callable[[], int] = time.perf_counter_ns) -> None:
        """``clock``: monotonic nanoseconds."""
        self.settings = settings
        self.unsampled = 0
        self.above_threshold = False  # at the last decision
        self._sampled = _Tally()
        self._clock = clock
        self._origin = clock()
        self._interval = _SECOND // settings.target_per_second
        self._ceiling = settings.threshold_per_second + settings.target_per_second
        self._arrivals = [_NEVER] * _SUB_WINDOWS
        self._slots = [_NEVER] * SLOTS  # the sampled requests of each slot in one second
        self._all = _NEVER  # the sampled requests of all slots in one second
        self._next = 0  # when the pacer lets the next request through
        self._key = secrets.token_hex(16)
        self._lock = threading.Lock()

    @property
    def sampled(self) -> int:
        return self._sampled.value()

    @property
    def active(self) -> bool:
        """Whether a request was left out, or the last one arrived above the threshold."""
        return self.above_threshold or self.unsampled > 0

    @property
    def currently_above_threshold(self) -> bool:
        """Whether arrivals in the current rolling second exceed the threshold (BootUI ``currentlyAboveThreshold``)."""
        window = max(0, self._clock() - self._origin) // _SUB_WINDOW
        rolling = 0
        for packed in self._arrivals:
            if 0 <= window - (packed >> _BITS) < _SUB_WINDOWS:
                rolling += packed & _COUNT
        return rolling > self.settings.threshold_per_second

    def left_out(self, of_the_others: str) -> list[str]:
        """A warning with whole-run counts once any request was left out, else empty."""
        if self.unsampled == 0:
            return []
        kept = self.sampled
        return [
            f"Adaptive sampling kept {kept} of {kept + self.unsampled} requests since the application started; "
            f"{of_the_others}"
        ]

    def slot(self, method: str, path: str) -> int:
        return hash(f"{self._key}{method[:16].upper()} {route_shape(path)}") % SLOTS

    def sample(self, method: str, path: str) -> bool:
        """The decision for one request, taken when it arrives."""
        settings = self.settings
        now = max(0, self._clock() - self._origin)
        window = now // _SUB_WINDOW
        arrivals = self._arrivals
        arrivals[window % _SUB_WINDOWS] = _bump(arrivals[window % _SUB_WINDOWS], window)
        rolling = 0
        for packed in arrivals:
            if 0 <= window - (packed >> _BITS) < _SUB_WINDOWS:
                rolling += packed & _COUNT
        second = now // _SECOND
        slot = self.slot(method, path)
        if rolling > settings.threshold_per_second:
            self.above_threshold = True
            return self._sample_above(now, second, slot)
        self.above_threshold = False
        self._slots[slot] = _bump(self._slots[slot], second)
        self._all = _bump(self._all, second)
        if (following := now + self._interval) > self._next:
            self._next = following
        self._sampled.add()
        return True

    def _sample_above(self, now: int, second: int, slot: int) -> bool:
        with self._lock:
            slots = self._slots
            if (
                _count(slots[slot], second) < self.settings.per_route_floor_per_second
                and _count(self._all, second) < self._ceiling
            ):
                self._next = max(self._next, min(now + _SECOND, max(now, self._next) + self._interval))
            elif now >= self._next:
                self._next = max(now - self._interval, self._next) + self._interval
            else:
                self.unsampled += 1
                return False
            slots[slot] = _bump(slots[slot], second)
            self._all = _bump(self._all, second)
        self._sampled.add()
        return True
