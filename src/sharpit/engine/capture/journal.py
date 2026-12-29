"""Bounded runtime journal behind the ``JournalSink`` port (BootUI ``RuntimeEventSink``, ``RuntimeJournal``).

Deviations from BootUI, for the owner's list:

- No drain thread: BootUI's ``JournalQueue`` hands events to a dispatcher thread; here ``offer`` appends to a
  ``deque`` under a lock in the caller's thread, so ``queueDepth`` is always 0 and ``queue-capacity`` is unused: it is
  parsed with BootUI's default and reported as ``queueCapacity``, but nothing waits in a queue, so nothing is refused at
  it. Retention is ``EvidenceRing``'s: at ``max-events`` or ``max-bytes`` the oldest routine event is evicted and
  counted, while the failed and slow events keep a tenth of ``max-events`` and compete by age beyond it. One layout
  change: BootUI holds two deques and merges them by sequence on every read. Here ``_events`` holds every event in order
  and ``_kept`` the flagged ones the eviction passed over, all older than ``_events``' first: a read is one walk.
  A rate, a percentile or a count per route reads only the unbroken run of the newest events (``_apart``): before it,
  ``_kept`` has the failed and slow events of a time whose routine ones are gone.
- Byte bound: BootUI's unset ``max-bytes`` is the smaller of 32 MB and 5 % of the maximum heap. Python exposes no
  stable, portable heap limit for an in-memory buffer, so sharpit uses the fixed 32 MiB cap.
- ``dropped`` is keyed by source, as BootUI's is, but also counts the offers BootUI returns uncounted: while
  suspended, from a source not configured, and one event larger than the whole byte bound. An offer whose source
  cannot be read is counted under a key no source has: ``reentrant`` (made by a thread that holds the lock or is
  copying an event: inside an append, a read or a copy) or ``failed`` (a non-string source, or an event that raised or
  nested too deep while it was copied).

Sources: the wiring passes ``runtime_journal_sources`` (``settings_registry.JOURNAL_SOURCES`` when unset). A new
source, such as a W6 sensor's (``processes``, ``files``, ``network``, ``code-paths``), is added to
``JOURNAL_SOURCES``; until then its events are refused and counted as ``source-disabled``, never silently lost.
"""

from __future__ import annotations

import itertools
import re
import secrets
import sys
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from types import MappingProxyType, NoneType
from typing import Any, NamedTuple, Protocol, cast

from sharpit.engine import sqltext
from sharpit.engine.capture.journal_events import http_route, opens_execution
from sharpit.engine.capture.request_sampler import RequestSampler
from sharpit.engine.capture.route_totals import RouteTotals, RouteTotalsSnapshot
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect

DEFAULT_MAX_BYTES = 32 * 1024 * 1024
_MAX_EVICTED_TRACES = 16_384
REENTRANT, FAILED = "reentrant", "failed"  # the dropped keys of offers without a readable source
_MAX_DEPTH = 32  # deeper than any event a sensor builds: a cycle
SCALAR_BYTES = 8  # estimate for a number, bool or None: the event's own field lengths, never sys.getsizeof
_SCALARS = (str, int, NoneType, bool, float)
_CONTAINERS = (dict, list)
_COUNTS = {"ai": frozenset({"inputTokens", "outputTokens"})}  # AiPayload's Long token counts: numbers, not secrets
DURABLE_STATUS_DEFAULTS: Mapping[str, int | bool] = MappingProxyType(
    {
        "offloadedEvents": 0,
        "durableOffloadedThrough": 0,
        "durableCaptureActive": False,
        "durableCaptureAccepted": 0,
        "durableCapturePending": 0,
        "durableCapturePendingBytes": 0,
        "durableCaptureDropped": 0,
        "durableCaptureQuarantined": 0,
        "durableCaptureWatermark": 0,
        # without a request sampler every request is recorded in full
        "adaptiveSamplingActive": False,
        "samplingThresholdPerSecond": 0,
        "sampledRequests": 0,
        "unsampledRequests": 0,
    }
)

Event = Mapping[str, object]
# event, size, offered at, loss start, flagged (failed or slow: the reserve's)
type _Entry = tuple[dict[str, object], int, int, int, bool]


class JournalSink(Protocol):
    """The publication port capture sources call: ``offer`` never blocks and never raises."""

    def offer(self, event: Event) -> bool: ...

    def records(self, source: str) -> tuple[dict[str, object], ...]: ...

    def accepts(self, source: str) -> bool: ...

    def count_dropped(self, key: str) -> None: ...


class _NullSink:
    def offer(self, event: Event) -> bool:
        del event  # the port's signature; the null sink takes nothing
        return False

    def records(self, source: str) -> tuple[dict[str, object], ...]:
        del source  # the port's signature; the null sink holds nothing
        return ()

    def accepts(self, source: str) -> bool:
        del source  # the port's signature; the null sink takes nothing
        return False

    def count_dropped(self, key: str) -> None:
        del key  # the port's signature; the null sink counts nothing


NULL_SINK: JournalSink = _NullSink()


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _snapshot(value: object, depth: int = 0) -> tuple[object, int]:
    """A deep, plain copy of ``value`` and its estimated size, in one walk.

    A host changing what it offered later changes neither the stored event nor its charged bytes. Too deep a value (a
    cycle) raises, and the offer is counted failed.
    """
    if depth > _MAX_DEPTH:
        raise ValueError("journal event nested too deep")
    kind = type(value)
    plain = value if kind in _CONTAINERS else _plain(value)
    if isinstance(plain, str):
        return plain, len(plain)
    if isinstance(plain, list | tuple):
        items: list[object] = []
        size = 0
        for item in cast("Sequence[object]", plain):
            stored, item_size = _snapshot(item, depth + 1)
            items.append(stored)
            size += item_size
        return items, size
    if kind is not dict and not isinstance(plain, Mapping):  # ``Mapping`` last: its check is a call in Python
        return plain, SCALAR_BYTES
    # a scalar of exactly these types needs no copy, so it takes no call; below the last level it is too deep
    scalars = ((), _SCALARS)[depth < _MAX_DEPTH]
    copied: dict[str, object] = {}
    size = 0
    for key, item in cast("Mapping[object, object]", plain).items():
        name = str(key)
        size += len(name)
        item_type = type(item)
        if item_type not in scalars:
            copied[name], item_size = _snapshot(item, depth + 1)
            size += item_size
        elif isinstance(item, str):
            copied[name] = item
            size += len(item)
        else:
            copied[name] = item
            size += SCALAR_BYTES
    return copied, size


def _copied(event: Event) -> tuple[object, int, int]:
    """``_snapshot`` with no start known: ``_append`` reads it from the copy."""
    stored, size = _snapshot(event)
    return stored, size, -1


def _flat(event: Event) -> tuple[object, int]:
    """``_snapshot``'s size for a flat event of scalars, without the copy: the caller handed the event over."""
    return event, sum(
        len(key) + (len(value) if isinstance(value, str) else SCALAR_BYTES) for key, value in event.items()
    )


# ported: JournalTextExposure: the runs a SQL shape keeps but cannot tell apart from a value, and what reads two ways
_ALTERNATIVE_QUOTE = re.compile(r"(?i)(?<![\w$])n?q'")
_DOUBLE_QUOTED = re.compile(r'"(?:[^"]|"")*+"?')
_UNREAD_NUMBER = re.compile(r"(?<![\w$.?])\.\d\w*+|\?[xXbB_]\w*+")
_UNTERMINATED_DOLLAR_QUOTE = re.compile(r"\$[^\W\d]\w*+\$.*+|\$\$.*+", re.DOTALL)
_READ_MASKER = Masker(Exposure.MASKED, True)  # compares two readings of a statement; never shown
_QUOTED_KEY = re.compile(r"`(\w++)`(?=\s*+[:=])|\[(\w++)\](?=\s*+[:=])")


_SHOWN = (str, bool, int, float, Mapping, list, tuple)  # what JSON and the masker read as they are

_THREAD_KEYS = frozenset({"thread", "endThread"})


def _plain(value: object) -> object:
    """A value JSON can show: bytes decoded, sets listed, any other object as its text, so masking can read it."""
    if isinstance(value, bytes | bytearray):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, memoryview):
        return cast("memoryview[int]", value).tobytes().decode("utf-8", "replace")
    if isinstance(value, set | frozenset):
        return sorted(cast("Iterable[object]", value), key=repr)
    return cast("object", value) if value is None or isinstance(value, _SHOWN) else str(value)


def _nested_comment(sql: str) -> bool:
    """A block comment opened inside another: PostgreSQL nests them, the normalizer closes at the first ``*/``."""
    start = sql.find("/*")
    while start >= 0:
        close, inner = sql.find("*/", start + 2), sql.find("/*", start + 2)
        if inner >= 0 and (close < 0 or inner < close):
            return True
        start = -1 if close < 0 else sql.find("/*", close + 2)
    return False


def _ambiguous(sql: str) -> bool:
    """A statement that reads differently by dialect (``JournalTextExposure.isAmbiguous``)."""
    if _ALTERNATIVE_QUOTE.search(sql) or _nested_comment(sql):
        return True
    if "\\" not in sql:
        return False
    plain = _statement(sql.replace("\\", ""), _READ_MASKER)
    return '"' in sql or plain != _statement(sql, _READ_MASKER)


def _statement(sql: str, masker: Masker) -> str:
    """The statement through the approved SQL text facade (A10): literals as ``?``, secrets masked."""
    return sqltext.statement_shape(masker, sql, Dialect.POSTGRESQL).text


def _literal_free(sql: str, masker: Masker) -> str:
    shape = _DOUBLE_QUOTED.sub("?", _statement(sql, masker))
    shape = _UNTERMINATED_DOLLAR_QUOTE.sub("?", _UNREAD_NUMBER.sub("?", shape))
    if (stray := shape.find("'")) >= 0:  # a quote the normalizer left open: nothing after it is shown
        shape = shape[:stray] + "?"
    return masker.mask_text(_QUOTED_KEY.sub(lambda m: m.group(1) or m.group(2), shape)) or ""


def _sql(sql: str, masker: Masker) -> str:
    """``JournalTextExposure.sql`` under MASKED: the literal-free shape, nothing after an ambiguous first quote."""
    quotes = [i for i in (sql.find("'"), sql.find('"')) if i >= 0]
    first_quote = min(quotes, default=-1)
    cut = sql.find("#")  # a MySQL comment, an operator elsewhere: nothing after it is shown
    if first_quote >= 0 and (cut < 0 or first_quote < cut) and _ambiguous(sql):
        cut = first_quote
    return _literal_free(sql, masker) if cut < 0 else _literal_free(sql[:cut], masker) + " ?"


def display_shape(sql: str) -> str:
    """``JournalTextExposure.displayShape``: literal-free shape of ``sql`` regardless of live exposure."""
    return _sql(sql, _READ_MASKER)


def _verbatim(masker: Masker) -> bool:
    """FULL exposure or secret masking off: text is shown as recorded (sharpit's own token still hidden)."""
    shown, hidden = masker.mask("password", "x")
    return shown is not None and not hidden


def _mask_string(shown: str, name: str, masker: Masker) -> str | None:
    if _verbatim(masker):
        return masker.mask_text(shown)
    lowered = name.lower()
    if lowered == "sql":
        return _sql(shown, masker)
    if lowered == "path":
        return masker.mask_path_every_matrix(shown)
    return masker.mask_text(shown)


def _mask(value: object, name: str, masker: Masker) -> object:
    shown, hidden = masker.mask(name, _plain(value))
    if hidden or shown is None:
        return shown
    if isinstance(shown, str):
        return _mask_string(shown, name, masker)
    if isinstance(shown, Mapping):
        return {str(key): _mask(item, str(key), masker) for key, item in cast("Mapping[object, object]", shown).items()}
    if isinstance(shown, list | tuple):
        return [_mask(item, name, masker) for item in cast("Sequence[object]", shown)]
    return shown


def _numbered_thread(key: str, value: str | None, masked: object, threads: dict[str, int] | None) -> object:
    if threads is not None and key in _THREAD_KEYS and masked and masked != value:
        return f"{masked} #{threads.setdefault(str(value), len(threads) + 1)}"
    return masked


def _started(event: Mapping[str, object], at: int) -> int:
    """The start of a request, an execution or a trace's event (``epochMillis``, else the sql event's ``startedAt``,
    else ``at``, when it was offered), the number its loss moves the horizon to; 0 for an event of none of them (it
    never moves it, as a start before the epoch cannot). A producer that built the event passes it to ``offer_flat``."""
    get = event.get
    if get("requestId") is None and get("executionId") is None and get("traceId") is None:
        return 0
    started = get("epochMillis")
    if type(started) is not int:  # the stored copy holds plain types: no helper call, no bool
        started = get("startedAt")
        if type(started) is not int:
            started = at
    return max(started, 0)


def _lost_start(event: Mapping[str, object], at: int, now: int) -> int | None:
    """Where losing ``event`` moves the loss horizon (BootUI ``EvidenceRing.lost``): its ``_started``, never past
    ``now``, so a stepped-back clock cannot hide every request until the restart. None for an event of no unit."""
    started = _started(event, at)
    return min(now, started) if started else None


def _flagged(event: Mapping[str, object]) -> bool:
    """BootUI's ``failedOrSlow`` of an event whose producer did not pass it: the field, else ``failed`` (mail, ai)."""
    return bool(event.get("failedOrSlow") or event.get("failed"))


def _is_profile_anchor(event: Mapping[str, object], request_id: str) -> bool:
    req = event.get("requestId")
    if req == request_id:
        return event.get("source") == "http"
    return req is None and event.get("executionId") == request_id and opens_execution(event)


def _profile_wants(
    event: Mapping[str, object],
    request_id: str,
    anchor_route: str | None,
    anchor_trace: str | None,
) -> bool:
    req = event.get("requestId")
    if req == request_id:
        return True
    exe = event.get("executionId")
    if req is None and isinstance(exe, str) and exe == request_id:
        return True
    source = event.get("source")
    if source == "gc":
        return True
    if source == "http":
        return (anchor_route is not None and http_route(event) == anchor_route) or (
            anchor_trace is not None and event.get("traceId") == anchor_trace
        )
    return (
        source == "ai"
        and req is None
        and exe is None
        and anchor_trace is not None
        and event.get("traceId") == anchor_trace
    )


def _select_profile_events(
    events: Sequence[_Entry], request_id: str, first: int
) -> tuple[dict[str, list[dict[str, object]]], dict[str, list[int]], str | None]:
    anchor: dict[str, object] | None = None
    for event, *_ in events:
        if _is_profile_anchor(event, request_id):
            anchor = event
    if anchor is None:
        return {}, {}, None
    anchor_route = http_route(anchor) if anchor.get("source") == "http" else None
    raw_trace = anchor.get("traceId")
    anchor_trace = raw_trace if isinstance(raw_trace, str) and raw_trace else None
    held: dict[str, list[dict[str, object]]] = {}
    held_seqs: dict[str, list[int]] = {}
    for seq, (event, *_) in enumerate(events, first):
        if _profile_wants(event, request_id, anchor_route, anchor_trace):
            source = cast("str", event.get("source"))
            held.setdefault(source, []).append(event)
            held_seqs.setdefault(source, []).append(seq)
    return held, held_seqs, anchor_trace


class FeedEvent(NamedTuple):
    """One raw event of a feed read: its stable sequence (row ids ``<runId>-<sequence>``) and its offered-at stamp."""

    sequence: int
    event: dict[str, object]
    stamp: int


class FeedWindow(NamedTuple):
    """A feed read: the kept events newest first, the ring length, how many events the read walked, and the sequence the
    unbroken run of the newest events starts at: an older one was kept only because it failed or was slow."""

    events: tuple[FeedEvent, ...]
    retained: int
    examined: int
    unbroken_from: int


class _Copying(threading.local):
    active = False


def _nothing() -> None:
    return None


class RuntimeJournal:
    """In-memory event ring: O(1) append, raw events kept, masking applied when records are read. Failed and slow events
    keep a reserved share of it (BootUI ``EvidenceRing``)."""

    name = "runtime-journal"

    def __init__(
        self,
        *,
        max_events: int = 50_000,
        max_bytes: int = DEFAULT_MAX_BYTES,
        queue_capacity: int = 10_000,
        sources: Iterable[str] | None = None,
        masker: Masker | None = None,
        run_id: str | None = None,
        sampler: RequestSampler | None = None,
    ) -> None:
        self.max_events = max(1, max_events)
        self.max_bytes = max(1, max_bytes)
        self.queue_capacity = max(1, queue_capacity)
        self.sources = None if sources is None else frozenset(sources)  # None: no filter (the wiring always passes one)
        self.masker = masker or Masker(Exposure.MASKED, True)
        self.run_id = run_id or secrets.token_hex(16)  # the context's, so a run filter matches its events
        self.sampler = sampler  # None: every request is recorded in full
        self._events: deque[_Entry] = deque()  # without a gap: the newest sequences, whatever ``_kept`` holds
        self._kept: deque[tuple[int, _Entry]] = deque()  # the reserve's events older than ``_events``, by sequence
        self._flagged = 0  # the flagged events of both
        self._bytes = 0
        self._accepted: dict[str, int] = {}
        self._dropped: Counter[str] = Counter()
        self._evicted = 0
        self._route_totals = RouteTotals()
        self._clears = 0  # internal clear boundary; not part of RuntimeJournalStatusDto
        self._cleared_events = False
        self._http_suspended = False
        self._loss_horizon: int | None = None  # EvidenceRing.lossHorizonMillis
        self._reentrant = 0  # a plain int, never a Counter key: a refusal during a read must not resize what it walks
        self._binding_bound: str | None = None
        self._accepting = True
        # publishes what a producer that must take no lock still holds: before a read, a clear or a stop, under no lock
        self.before_read: Callable[[], None] = _nothing
        # the sources taken now, None for all: a producer that finds its own missing calls ``count_refused`` instead
        self.active_sources: frozenset[str] | None = self.sources
        self._evicted_traces: OrderedDict[str, None] = OrderedDict()
        self._unsampled_ids: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.RLock()
        self._clearing = threading.Lock()  # a clear walks what it dropped under this, never under the ring lock
        self._owned = cast("Any", self._lock)._is_owned  # whether THIS thread holds the lock
        self._copying = _Copying()  # set while this thread runs the host copy, which runs outside the lock

    @property
    def reserved_capacity(self) -> int:
        """The events the reserve holds (BootUI ``DEFAULT_RESERVED_SHARE_PERCENT``, 10): never the whole journal."""
        return self.max_events // 10

    def offer(self, event: Event) -> bool:
        return self._offer(event, _copied)

    def offer_flat(
        self,
        event: dict[str, str | int | bool | None],
        size: int | None = None,
        started: int = -1,
        flagged: bool | None = None,
    ) -> bool:
        """``offer`` for an event of plain scalars the caller hands over and never touches again: no deep copy.

        A per-statement producer passes ``size``, which must equal what ``_flat`` charges (its test proves it); a size
        below 1 is not trusted, and the event is walked instead, so it never bypasses ``max_bytes``. ``started`` is
        what ``_started`` answers for the event, which a producer that built it knows without a lookup (an eviction
        then reads one int); below 0 it is read from the event. ``flagged`` is BootUI's ``failedOrSlow``: the event is
        the reserve's. Without it a sized event is routine, and any other is read (``_flagged``).
        """
        if size is None or size < 1:
            return self._offer(event, lambda stored: (*_flat(stored), started), flagged)
        if self._owned() or self._copying.active:
            self.count_dropped(REENTRANT)
            return False
        try:
            source = event["source"]
        except Exception:  # noqa: BLE001 - publishing never raises into the host
            self.count_dropped(FAILED)
            return False
        if type(source) is not str:
            self.count_dropped(FAILED)
            return False
        stored: dict[str, Any] = event
        with self._lock:
            try:
                active = self.active_sources
                if active is not None and source not in active:
                    self._dropped[source] += 1  # suspended, or a source not configured: counted, never silently lost
                    return False
                max_bytes = self.max_bytes
                if type(started) is int and started >= 0 and size <= max_bytes and source != "http":
                    events, stamp = self._events, time.time_ns() // 1_000_000
                    events.append((stored, size, stamp, started, flagged is True))
                    self._bytes = held = self._bytes + size
                    if flagged:
                        self._flagged += 1
                    self._accepted[source] = self._accepted.get(source, 0) + 1
                    if held > max_bytes or len(events) + len(self._kept) > self.max_events:
                        self._evict(stamp)  # a full ring, as a long-running application's is: every event evicts one
                    return True
                return self._append((stored, size, started, flagged is True), source)
            except Exception:  # noqa: BLE001 - publishing never raises into the host
                self._dropped[FAILED] += 1
                return False

    def _offer(
        self, event: Event, store: Callable[[Event], tuple[object, int, int]], flagged: bool | None = None
    ) -> bool:
        if self._owned() or self._copying.active:  # in an append, read or copy: never recurse
            self.count_dropped(REENTRANT)  # before any copy of the event
            return False
        self._copying.active = True
        try:
            source = event.get("source")  # the host's own value, as on release: a copy turns bytes into a string
            prepared = store(event)  # host ``__str__``/``__repr__`` run here, before the lock: no one waits on them
        except Exception:  # noqa: BLE001 - publishing never raises into the host; the event is dropped and counted
            self.count_dropped(FAILED)
            return False
        finally:
            self._copying.active = False
        if not isinstance(source, str):
            self.count_dropped(FAILED)
            return False
        with self._lock:
            try:
                if flagged is None:
                    flagged = _flagged(cast("Event", prepared[0]))
                return self._append((*prepared, flagged), source)
            except Exception:  # noqa: BLE001 - as above
                self._dropped[FAILED] += 1
                return False

    def _append(self, prepared: tuple[object, int, int, bool], source: str) -> bool:
        stored, size, started, flagged = prepared  # a plain copy: no method of the host's event runs under the lock
        if not self._accepting or (self.sources is not None and source not in self.sources):
            self._dropped[source] += 1  # suspended, or a source not configured: counted, never silently lost
            return False
        if source == "http":
            self._route_totals.record_event(cast("Event", stored))  # kept or not: counted, as BootUI
        stamp = time.time_ns() // 1_000_000
        max_bytes = self.max_bytes
        if size > max_bytes:
            self._dropped[source] += 1  # one event larger than the whole byte bound
            self._lose(cast("Event", stored), stamp, stamp)  # EvidenceRing.add (v2.3.0): lost too
            return False
        if started < 0:  # a producer that did not say where this event starts
            started = _lost_start(cast("Event", stored), stamp, sys.maxsize) or 0  # uncapped: now is later
        self._events.append((cast("dict[str, object]", stored), size, stamp, started, flagged))
        self._bytes += size
        self._flagged += flagged
        try:
            self._accepted[source] += 1
        except KeyError:
            self._accepted[source] = 1
        if self._bytes > max_bytes or len(self._events) + len(self._kept) > self.max_events:
            self._evict(stamp)
        return True

    def _evict(self, stamp: int) -> None:
        """``EvidenceRing.add``'s loop: the new event is stored and counted first, so it competes too."""
        max_bytes, events, kept = self.max_bytes, self._events, self._kept
        over = len(events) + len(kept) - self.max_events
        while over > 0 or self._bytes > max_bytes:
            self._binding_bound = "COUNT" if over > 0 else "BYTES"
            over -= 1
            # inline: with a routine event first and none kept apart, ``_evict_one`` takes the first in every case
            evicted_event, removed, _, lost, flagged = self._evict_one() if kept or events[0][4] else events.popleft()
            if flagged:
                self._flagged -= 1
            if evicted_event.get("source") == "http" and isinstance((trace_id := evicted_event.get("traceId")), str):
                self._remember_evicted_trace(trace_id)
            self._bytes -= removed
            self._evicted += 1
            if lost > stamp:  # EvidenceRing.lost (v2.3.0): the start the event recorded, never past now
                lost = stamp
            if lost > (self._loss_horizon or 0):
                self._loss_horizon = lost

    def _evict_one(self) -> _Entry:
        """``EvidenceRing.evictOne``: the oldest event while more are flagged than the reserve holds, else the oldest
        routine one. A flagged event passed over moves to ``_kept``, once in its life.

        shortcut: one append passes over a whole run of flagged events, at most ``reserved_capacity`` (5,000 by default:
        2.4 ms under the lock, once per run); move a few per append if a producer's latency ever shows it."""
        events, kept = self._events, self._kept
        if self._flagged <= self.reserved_capacity:
            while events and events[0][4]:
                kept.append((sum(self._accepted.values()) - len(events), events.popleft()))
            if events:
                return events.popleft()
        return kept.popleft()[1] if kept else events.popleft()

    def _retained(self) -> Iterator[_Entry]:
        """Every retained event, oldest first."""
        return itertools.chain((entry for _, entry in self._kept), self._events)

    def _apart(self) -> int:
        """How many events of ``_kept`` are older than the unbroken run of the newest events. The run is ``_events``,
        and the end of ``_kept`` when an eviction found no routine event and passed over every flagged one."""
        first, apart = sum(self._accepted.values()) - len(self._events), len(self._kept)
        for sequence, _ in reversed(self._kept):
            if sequence != first - 1:
                break
            first, apart = sequence, apart - 1
        return apart

    def _remember_evicted_trace(self, trace_id: str) -> None:
        traces = self._evicted_traces
        if trace_id in traces:
            traces.move_to_end(trace_id)
            return
        traces[trace_id] = None
        if len(traces) > _MAX_EVICTED_TRACES:
            traces.popitem(last=False)

    def _remember_unsampled_id(self, request_id: str) -> None:
        ids = self._unsampled_ids
        if request_id in ids:
            ids.move_to_end(request_id)
            return
        ids[request_id] = None
        if len(ids) > _MAX_EVICTED_TRACES:
            ids.popitem(last=False)

    def _lose(self, event: Mapping[str, object], at: int, now: int) -> None:
        """``EvidenceRing.lost`` for the oversize event, a cold path (the eviction loop does the same inline)."""
        started = _lost_start(event, at, now)
        if started is not None and started > (self._loss_horizon or 0):
            self._loss_horizon = started

    def accepts(self, source: str) -> bool:
        """Whether ``source`` is a configured source: a paused SQL Trace panel still feeds the journal then."""
        return self._accepting and (self.sources is None or source in self.sources)

    @property
    def paused(self) -> bool:
        return not self._accepting

    def sample_request(self, method: str, path: str) -> bool:
        """Whether a request that arrives is recorded in full (BootUI ``RuntimeJournal.sampleRequest``)."""
        return self.sampler is None or not self._accepting or self.sampler.sample(method, path)

    def count_unsampled(
        self,
        method: str,
        route: str | None,
        status: int,
        duration_ns: int,
        started_at: int,
        no_route: bool = False,
        request_id: str | None = None,
    ) -> None:
        """Count a finished request of which no event is kept (BootUI ``recordUnsampledRequest``). ``route`` is the
        matched template; ``started_at`` is epoch milliseconds; ``no_route`` as the event's ``noRoute``."""
        with self._lock:
            if self.accepts("http"):
                self._route_totals.record(method, route, status, duration_ns, False, started_at, no_route)
                if request_id:
                    self._remember_unsampled_id(request_id)
            else:
                self._dropped["http"] += 1

    def was_unsampled(self, request_id: str | None) -> bool:
        """Whether ``request_id`` belongs to a request that adaptive sampling left out."""
        if not request_id:
            return False
        with self._lock:
            return request_id in self._unsampled_ids

    def sql_cursor(self) -> int:
        """Return the SQL events accepted so far, at connection checkout."""
        return self._accepted.get("sql", 0)

    def count_refused(self, source: str) -> None:
        """Count an offer of a source that ``active_sources`` leaves out, as ``offer_flat`` counts it, for a producer
        that then builds no event."""
        self.count_dropped(REENTRANT if self._copying.active else source)

    def count_dropped(self, key: str, count: int = 1) -> None:
        """Count an offer a producer refused itself (a source not accepted, a record raised while it was building an
        event), or ``count`` of them. Under the lock the other writers hold. A call from a thread that already holds it
        (a finalizer inside a read) is counted ``reentrant`` whatever its key: it must not add a key to a counter that
        read is walking."""
        held = self._owned()  # before taking the (reentrant) lock, which makes every caller its owner
        with self._lock:
            if key == REENTRANT or held:
                self._reentrant += count
            else:
                self._dropped[key] += count

    def records(self, source: str) -> tuple[dict[str, object], ...]:
        self.before_read()
        with self._lock:
            events = tuple(event for event, *_ in self._retained() if event.get("source") == source)
        return self._masked(source, events)

    def _masked(
        self,
        source: str,
        events: Iterable[dict[str, object]],
        memo: dict[tuple[str, str | None], object] | None = None,
        threads: dict[str, int] | None = None,
    ) -> tuple[dict[str, object], ...]:
        """``threads`` numbers the thread names that are masked: the readers of a view join events by thread."""
        counts = _COUNTS.get(source, frozenset())
        masker = self.masker
        # one read sees the same texts over and over (a statement's shape, a thread name, a request's id on each of its
        # events): each is masked once. Only text and None are kept, whose result is immutable and depends on nothing
        # but (key, value) during one read; ``view`` shares one memo across its sources.
        memo = {} if memo is None else memo

        def shown(key: str, value: object) -> object:
            if key in counts and _count(value):
                return value
            kind = type(value)
            if kind is int or kind is bool or kind is float:
                return masker.mask(key, value)[0]  # what ``_mask`` answers for a plain number, without its walk
            if value is not None and kind is not str:
                return _mask(value, key, masker)
            entry = (key, cast("str | None", value))
            if entry not in memo:
                memo[entry] = _numbered_thread(key, entry[1], _mask(value, key, masker), threads)
            return memo[entry]

        return tuple({key: shown(key, value) for key, value in event.items()} for event in events)

    def feed_window(self, sources: AbstractSet[str], limit: int) -> FeedWindow:
        """The newest ``limit`` events, newest first, kept when of ``sources``; raw: the caller masks what it shows."""
        self.before_read()
        kept: list[FeedEvent] = []
        examined = 0
        with self._lock:  # not ``_clearing``: the feed does not read the loss horizon
            newest = sum(self._accepted.values()) - 1  # never decremented: a sequence is never reused
            rows = itertools.chain(zip(itertools.count(newest, -1), reversed(self._events)), reversed(self._kept))
            for sequence, entry in itertools.islice(rows, max(limit, 0)):
                examined += 1
                if entry[0].get("source") in sources:
                    kept.append(FeedEvent(sequence, entry[0], entry[2]))
            retained = len(self._events) + len(self._kept)
            return FeedWindow(tuple(kept), retained, examined, newest + 1 - (retained - self._apart()))

    def masked_events(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[tuple[str, str | None], object] | None = None
    ) -> tuple[dict[str, object], ...]:
        """``records``' masking of ``events`` of ``source``, a reduced event of one field included."""
        return self._masked(source, events, memo)

    def view(
        self,
        sources: Iterable[str],
        *,
        completeness: dict[str, int] | None = None,
        totals: list[RouteTotalsSnapshot] | None = None,
    ) -> tuple[dict[str, Any], dict[str, tuple[dict[str, object], ...]], int | None, int | None]:
        """``status()``, ``records(s)`` per source, the newest event's epoch ms and the loss horizon (BootUI
        ``lossHorizonMillis``: the latest start of an evicted or cleared unit-of-work event, None while none was lost)
        from ONE lock acquisition. ``totals`` receives the ``route_totals()`` of the same moment."""
        self.before_read()
        held: dict[str, list[dict[str, object]]] = {s: [] for s in sources}
        with self._clearing, self._lock:  # a clear still walking what it dropped has not raised the horizon: wait
            status = self._status()
            if completeness is not None:
                completeness["clears"] = self._clears
                completeness["httpSuspended"] = int(self._http_suspended)
                completeness["clearedEvents"] = int(self._cleared_events)
                apart = itertools.islice(self._kept, self._apart())
                completeness.update(Counter(f"reserved:{entry[0].get('source')}" for _, entry in apart))
            horizon = self._loss_horizon
            counted = self._route_totals.snapshot() if totals is not None else None
            newest = None
            for event, _, stamp, _, _ in self._retained():  # one pass, whatever the number of sources read
                if (bucket := held.get(cast("str", event.get("source")))) is not None:
                    bucket.append(event)
                newest = stamp if newest is None or stamp > newest else newest  # BootUI takes the max epoch
        memo: dict[tuple[str, str | None], object] = {}
        if totals is not None and counted is not None:
            totals.append(self._masked_totals(counted, memo))
        threads: dict[str, int] = {}
        return status, {s: self._masked(s, events, memo, threads) for s, events in held.items()}, newest, horizon

    def evicted_request_of(self, trace_id: str | None) -> bool:
        """Whether an HTTP request with ``trace_id`` was evicted from the ring."""
        if not trace_id:
            return False
        with self._lock:
            return trace_id in self._evicted_traces

    def request_profile_view(
        self, request_id: str
    ) -> tuple[
        dict[str, Any],
        dict[str, tuple[dict[str, object], ...]],
        int | None,
        frozenset[str],
        dict[str, tuple[int, ...]],
    ]:
        """Targeted profile read under ``_clearing`` and ``_lock``; masks outside both locks. The sequences order the
        events; those before the unbroken run are negative."""
        self.before_read()
        with self._clearing, self._lock:
            status = self._status()
            horizon = self._loss_horizon
            if request_id and request_id.strip():
                held, held_seqs, anchor_trace = _select_profile_events(
                    tuple(self._retained()), request_id, -self._apart()
                )
                evicted_traces = (
                    frozenset((anchor_trace,))
                    if anchor_trace is not None and anchor_trace in self._evicted_traces
                    else frozenset[str]()
                )
            else:
                held, held_seqs, evicted_traces = {}, {}, frozenset[str]()
        memo: dict[tuple[str, str | None], object] = {}
        masked = {s: self._masked(s, events, memo) for s, events in held.items()}
        sequences = {s: tuple(seqs) for s, seqs in held_seqs.items()}
        return status, masked, horizon, evicted_traces, sequences

    def suspend(self) -> None:
        self.before_read()
        with self._lock:
            self._http_suspended = True
            self._accepting = False
            self.active_sources = frozenset()

    def mark_http_suspended(self) -> None:
        """Record a capture-hook transition, never work on the per-request path."""
        with self._lock:
            self._http_suspended = True

    def resume(self) -> None:
        with self._lock:
            self._accepting = True
            self.active_sources = self.sources

    def discard(self) -> None:
        self.before_read()
        with self._clearing:  # a producer never takes it; a read waits on it
            with self._lock:
                cleared = self._retained()  # over the two deques dropped here, walked outside the lock
                if self._events or self._kept:
                    self._cleared_events = True
                self._events, self._kept, self._bytes, self._flagged = deque(), deque(), 0, 0
                self._clears += 1
                self._route_totals.clear()
                self._evicted_traces.clear()
            now = time.time_ns() // 1_000_000
            latest = 0  # a running max: no list of up to ``max_events`` starts is built
            for event, _, at, _, _ in cleared:
                if (started := _lost_start(event, at, now)) is not None and started > latest:
                    latest = started
            if latest:  # a running request loses what it recorded before the clear
                with self._lock:
                    self._loss_horizon = max(latest, self._loss_horizon or 0)

    def status(self) -> dict[str, Any]:
        self.before_read()
        with self._lock:
            return self._status()

    def _status(self) -> dict[str, Any]:
        """``RuntimeJournalStatusDto``; ``recorded`` lists only sources with events (``byPropertyName``)."""
        dropped = dict(self._dropped)
        if self._reentrant:
            dropped[REENTRANT] = dropped.get(REENTRANT, 0) + self._reentrant  # add: never hide a source of that name
        return {
            "enabled": True,
            "runId": self.run_id,
            "retainedEvents": len(self._events) + len(self._kept),
            "retainedBytes": self._bytes,
            "maxEvents": self.max_events,
            "maxBytes": self.max_bytes,
            "reservedEvents": min(self._flagged, self.reserved_capacity),
            "reservedCapacity": self.reserved_capacity,
            "evictedEvents": self._evicted,
            "bindingBound": self._binding_bound,
            "oldestRetainedAt": next((entry[2] for entry in self._retained()), None),
            "queueDepth": 0,
            "queueCapacity": self.queue_capacity,
            "recorded": dict(self._accepted),
            "dropped": dropped,
            "droppedEvents": sum(dropped.values()),
            "previousRuns": [],
            "previousRunsUnavailable": None,
            "agentEvidence": None,
            **DURABLE_STATUS_DEFAULTS,
            **self._sampling_status(),
        }

    def _sampling_status(self) -> dict[str, int | bool]:
        if (sampler := self.sampler) is None:
            return {}
        return {
            "adaptiveSamplingActive": sampler.active,
            "samplingThresholdPerSecond": sampler.settings.threshold_per_second,
            "sampledRequests": sampler.sampled,
            "unsampledRequests": sampler.unsampled,
        }

    def route_totals(self) -> RouteTotalsSnapshot:
        """The requests of each route since the last clear, those of evicted events included, the route masked as
        ``records`` masks it."""
        with self._lock:  # first, as a writer takes them: an offer a finalizer makes here is refused, never waits
            totals = self._route_totals.snapshot()
        return self._masked_totals(totals)

    def _masked_totals(
        self, totals: RouteTotalsSnapshot, memo: dict[tuple[str, str | None], object] | None = None
    ) -> RouteTotalsSnapshot:
        shown = self._masked("http", ({"route": row.route} for row in totals.routes), memo)
        rows = zip(totals.routes, shown, strict=True)
        return totals._replace(routes=tuple(row._replace(route=cast("str | None", s["route"])) for row, s in rows))

    def request_routes(self, ids: AbstractSet[str]) -> dict[str, str]:
        """Route labels for requested HTTP events still retained in the journal."""
        if not ids:
            return {}
        with self._lock:
            events = tuple(self._retained())
        return self._request_routes((event for event, *_ in events if event.get("source") == "http"), ids)

    def _request_routes(self, events: Iterable[dict[str, object]], ids: AbstractSet[str]) -> dict[str, str]:
        routes: dict[str, str] = {}
        for event in events:
            request_id = event.get("requestId")
            route = event.get("route")
            if isinstance(request_id, str) and request_id in ids and isinstance(route, str):
                routes[request_id] = route
                if len(routes) == len(ids):
                    break
        return routes
