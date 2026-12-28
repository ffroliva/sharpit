"""The resident audit hook (W6 lane S3): one ``sys.addaudithook`` dispatcher a process can never remove.

It is installed on the first ``enable`` and never before, so a process that configures no sensor has no hook. It stays
installed after ``release``: with nothing subscribed it does a dict lookup and returns. A subscription holds its sink
weakly, so a dropped context is not kept alive by the hook. The dispatcher never raises, never re-enters (an event
fired from inside a sensor or a sink is ignored on that thread) and never logs.

CPython drops a new hook without a word when an earlier hook of the process raises an error for it. One event of
sharpit's own, right after the hook was added, tells whether it is heard; if not, every sensor counts ``sinksOff``.
"""

from __future__ import annotations

import contextlib
import sys
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from sharpit.engine.capture.journal import SCALAR_BYTES, JournalSink
from sharpit.engine.sensors.gaps import Gaps

_PROCESS_KEYS = ("source", "kind", "target", "requestId", "at", "callSite", "threadName")
_PROCESS_BASE = sum(map(len, _PROCESS_KEYS)) + len("processes") + len("start") + 2 * SCALAR_BYTES
_FILE_KEYS = ("source", "kind", "target", "origin", "location", "requestId", "at", "callSite", "threadName")
FILE_BASE = sum(map(len, _FILE_KEYS)) + len("files") + len("unknown") + 2 * SCALAR_BYTES
_SINK_KEYS = (
    "source", "kind", "target", "parameter", "location",
    "numeric", "bareLiteral", "crossesLiteral", "positionUnknown",
    "callSite", "at", "requestId", "rawHash", "parameterHash", "redactedHash",
)  # fmt: skip
_SINK_BASE = sum(map(len, _SINK_KEYS)) + len("security-sinks") + 8 * SCALAR_BYTES


def _sink_row_size(row: Mapping[str, Any]) -> int:
    return (
        _SINK_BASE
        + len(row["kind"])
        + (SCALAR_BYTES if (target := row["target"]) is None else len(target))
        + len(row["parameter"])
        + (SCALAR_BYTES if (loc := row.get("location")) is None else len(str(loc)))
        + (SCALAR_BYTES if (site := row["callSite"]) is None else len(site))
        + (SCALAR_BYTES if (req := row["requestId"]) is None else len(req))
    )


def row_size(row: Mapping[str, Any]) -> int:
    """The byte charge ``RuntimeJournal._flat`` computes for a sensor row, without walking its items."""
    source = row.get("source")
    if source == "files":
        return (
            FILE_BASE
            + len(row["kind"])
            + len(row["target"])
            + len(row["location"])
            + (SCALAR_BYTES if (req := row["requestId"]) is None else len(req))
            + (SCALAR_BYTES if (th := row["threadName"]) is None else len(th))
        )
    if source == "processes":
        return (
            _PROCESS_BASE
            + len(row["target"])
            + (SCALAR_BYTES if (req := row["requestId"]) is None else len(req))
            + (SCALAR_BYTES if (th := row["threadName"]) is None else len(th))
        )
    return _sink_row_size(row) if source == "security-sinks" else 0


def row_started(row: Mapping[str, Any]) -> int:
    return 0 if row.get("requestId") is None else row["at"]


class Sensor(Protocol):
    name: str
    events: tuple[str, ...]

    def record(self, event: str, args: tuple[Any, ...]) -> Iterable[Mapping[str, object]]: ...


_PROBE = "sharpit.hook"


class _Probe:
    """The sensor that listens once, for the event the hub raises itself."""

    name = _PROBE
    events: tuple[str, ...] = (_PROBE,)
    heard = False

    def record(self, event: str, args: tuple[Any, ...]) -> tuple[()]:
        del event, args
        self.heard = True
        return ()


class _Busy(threading.local):
    active = False


BUSY = _Busy()  # one flag for every hub, the watch of ``sinks/watch.py`` included: a sensor never observes a sensor


class _Subscription:
    __slots__ = ("flat", "gaps", "on", "record", "record_flat", "sensor", "sink")

    def __init__(self, sensor: Sensor, sink: JournalSink, gaps: Gaps) -> None:
        self.sensor = sensor
        self.gaps = gaps
        self.record = sensor.record
        self.sink: weakref.ReferenceType[Any] = weakref.ref(sink)
        self.flat = hasattr(sink, "offer_flat")
        record_flat: Any = getattr(sensor, "record_flat", None)
        self.record_flat: Any = (
            record_flat
            if callable(record_flat)
            # Instance-patched record methods use the generic path above.
            and getattr(sensor.record, "__func__", None) is getattr(type(sensor), "record", None)
            else None
        )
        self.on = True


class AuditHub:
    def __init__(self, add_hook: Callable[[Callable[[str, tuple[Any, ...]], None]], None] | None = None) -> None:
        self._add_hook = add_hook
        self._installed = False
        self._refused = False
        self._subs: dict[int, _Subscription] = {}  # by id(sensor): a sensor is subscribed once
        self._by_event: dict[str, tuple[_Subscription, ...]] = {}  # rebuilt on change; the hook only reads it
        self._lock = threading.Lock()
        self._busy = BUSY

    @property
    def installed(self) -> bool:
        return self._installed

    def enable(self, sensor: Sensor, sink: JournalSink, gaps: Gaps | None = None) -> None:
        """``gaps`` is told of every error of the sensor."""
        with self._lock:
            sub = self._subs[id(sensor)] = _Subscription(sensor, sink, Gaps() if gaps is None else gaps)
            self._rebuild()
            if not self._installed:
                (self._add_hook or sys.addaudithook)(self._dispatch)
                self._installed = True
                self._refused = self._add_hook is None and not self._is_heard(sink)
            if self._refused:
                sub.gaps["sinksOff"] += 1

    def _is_heard(self, sink: JournalSink) -> bool:
        """Whether CPython took the hook; the caller holds the lock."""
        probe = _Probe()
        self._by_event = {**self._by_event, _PROBE: (_Subscription(probe, sink, Gaps()),)}
        with contextlib.suppress(Exception):  # an earlier hook may raise for an event it does not know
            sys.audit(_PROBE)
        self._rebuild()
        return probe.heard

    def disable(self, sensor: Sensor) -> bool:
        """Switch ``sensor`` off, keeping nothing but the flag test per event; False when it was not on."""
        with self._lock:
            sub = self._subs.pop(id(sensor), None)
            self._rebuild()
            return sub is not None

    def is_on(self, sensor: Sensor) -> bool:
        sub = self._subs.get(id(sensor))
        return sub is not None and sub.sink() is not None

    def release(self, sensor: Sensor | None = None) -> None:
        """Drop one sensor's subscription, or every one; the dispatcher stays installed, inert."""
        if sensor is not None:
            self.disable(sensor)
            return
        with self._lock:
            self._subs.clear()
            self._rebuild()

    def _rebuild(self) -> None:
        by_event: dict[str, list[_Subscription]] = {}
        for sub in self._subs.values():
            for event in sub.sensor.events:
                by_event.setdefault(event, []).append(sub)
        self._by_event = {event: tuple(subs) for event, subs in by_event.items()}

    def _dispatch(self, event: str, args: tuple[Any, ...]) -> None:
        try:  # no line of an audit hook runs unguarded: at interpreter shutdown even the thread-local can fail
            subs = self._by_event.get(event)
            if subs is None:
                return
            busy = self._busy
            if busy.active:
                return
            busy.active = True
            try:
                for sub in subs:
                    if sub.flat and sub.record_flat is not None:
                        sink = sub.sink()
                        if sink is not None:
                            try:
                                sub.record_flat(event, args, sink.offer_flat)
                            except Exception:  # noqa: BLE001 - an audit hook must never raise into the host's call
                                sub.gaps["errors"] += 1
                    else:
                        self._deliver(sub, event, args)
            finally:
                busy.active = False
        except Exception:  # noqa: S110 - an audit hook must never raise into the host's call
            pass

    @staticmethod
    def _deliver(sub: _Subscription, event: str, args: tuple[Any, ...]) -> None:
        sink = sub.sink()
        if sink is None:
            return  # the context is gone: skipped here, dropped at the next release
        try:
            if sub.flat:  # a sensor's row is flat scalars it never touches again
                for row in sub.record(event, args):
                    sink.offer_flat(row, row_size(row), row_started(row))
            else:
                for row in sub.record(event, args):
                    sink.offer(row)
        except Exception:  # noqa: BLE001 - an audit hook must never raise into the host's call
            sub.gaps["errors"] += 1


hub = AuditHub()
