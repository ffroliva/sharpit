"""Per-sensor rings of accepted rows, and the tee that feeds them (BootUI feeds its store from the agent's own ring).

The ring is fed from a sensor's own row before the journal's source filter, so narrowing the journal's sources never
empties a Side Effects tab. The hook-thread append takes no lock of its own: each ring is a bounded ``deque`` that
drops its oldest row, counted.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable

from sharpit.engine.capture.journal import Event, JournalSink

RING_CAPACITY = 10_000  # the store's MAX_PENDING (SideEffectsStore.java:46)
REQUEST_ROWS = 100  # moved at one request end, under a millisecond; the rest at the next end or read
SINKS = "security-sinks"
RINGED = ("processes", "files", SINKS)


def _nothing() -> None:
    return None


class SensorRows:
    def __init__(self) -> None:
        self._rings: dict[object, deque[dict[str, object]]] = {name: deque(maxlen=RING_CAPACITY) for name in RINGED}
        self._dropped: dict[object, int] = dict.fromkeys(RINGED, 0)
        self._cleared: dict[str, int] = dict.fromkeys(RINGED, 0)
        self.before_read: Callable[[], None] = _nothing  # publishes what a ``HandOver`` still holds

    def append(self, row: dict[str, object]) -> None:
        source = row.get("source")
        if (ring := self._rings.get(source)) is None:
            return
        if len(ring) == RING_CAPACITY:
            self.count_dropped(source)
        ring.append(row)

    def count_dropped(self, source: object) -> None:
        # shortcut: two racing appends may count one drop twice or not at all; the count is advisory
        self._dropped[source] += 1

    def drain(self, sensor: str) -> list[dict[str, object]]:
        self.before_read()
        ring = self._rings.get(sensor)
        if ring is None:
            return []
        taken: list[dict[str, object]] = []
        for _ in range(len(ring)):
            try:
                taken.append(ring.popleft())
            except IndexError:  # another reader emptied it
                break
        return taken

    def dropped(self, sensor: str) -> int:
        return self._dropped.get(sensor, 0)

    def cleared_at(self, sensor: str) -> int:
        return self._cleared.get(sensor, 0)

    def clear(self, sensor: str, now: int) -> None:
        if (ring := self._rings.get(sensor)) is not None:
            ring.clear()
            self._cleared[sensor] = now


class TeeSink:
    """The whole ``JournalSink`` protocol: rings a ringed sensor's row, then hands every call to the journal."""

    def __init__(self, journal: JournalSink, rows: SensorRows) -> None:
        self._journal = journal
        self._rows = rows
        self._rings = rows._rings  # pyright: ignore[reportPrivateUsage]
        self._rings_get = rows._rings.get  # pyright: ignore[reportPrivateUsage]
        self._dropped = rows._dropped  # pyright: ignore[reportPrivateUsage]
        self._journal_offer_flat = getattr(journal, "offer_flat", None)
        self._flat = self._journal_offer_flat is not None

    def offer(self, event: Event) -> bool:
        try:  # publishing never raises into the host
            self._rows.append(dict(event))
        except Exception:  # noqa: BLE001
            self._rows.count_dropped(SINKS)  # a row that cannot be kept may be a match
        return self._journal.offer(event)

    def offer_flat(self, event: dict[str, str | int | bool | None], size: int | None = None, started: int = -1) -> bool:
        try:  # publishing never raises into the host
            if (ring := self._rings_get(source := event["source"])) is not None:
                if len(ring) == RING_CAPACITY:
                    self._dropped[source] += 1
                ring.append(event)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            self._rows.count_dropped(SINKS)
        if (offer_flat := self._journal_offer_flat) is not None:
            return offer_flat(event, size, started)  # type: ignore[no-any-return]
        return self._journal.offer(event)

    def records(self, source: str) -> tuple[dict[str, object], ...]:
        return self._journal.records(source)

    def accepts(self, source: str) -> bool:
        return self._journal.accepts(source)

    def count_dropped(self, key: str) -> None:
        self._journal.count_dropped(key)


class HandOver:
    """Rows a callback inside the host's own call leaves without a lock; the end of a request or a read publishes them.

    ``close`` ends a recording exactly: what a call still in progress adds after it reaches nobody. A row lost at the
    bound is in the Side Effects count at once, and in the journal's, which takes a lock, from the next read on.
    shortcut: a child forked while another thread publishes waits for ever at its first read, as it does for the
    journal's own lock; register both at fork when a host forks while it serves.
    """

    def __init__(self, sink: TeeSink, rows: SensorRows) -> None:
        self._sink = sink
        self._counts = rows
        self._held: deque[dict[str, str | int | bool | None]] | None = None
        self._lost = 0  # rows the journal has not counted yet
        self._publishing = threading.Lock()  # a reader waits for rows another one is moving; ``put`` never takes it

    def open(self) -> None:
        self._held = deque(maxlen=RING_CAPACITY)

    def put(self, row: dict[str, str | int | bool | None]) -> None:
        if (held := self._held) is None:
            self._counts.count_dropped(row["source"])
            return
        if len(held) == RING_CAPACITY:
            self._counts.count_dropped(row["source"])
            self._lost += 1
        held.append(row)

    def flush(self) -> None:
        with self._publishing:
            self._publish(self._held)

    def flush_some(self) -> None:
        """At the end of a request: a bounded number of rows, and none while another thread moves them."""
        if not self._held or not self._publishing.acquire(blocking=False):
            return
        try:
            self._move(self._held, REQUEST_ROWS)
        finally:
            self._publishing.release()

    def close(self) -> None:
        with self._publishing:  # swapped under it: a reader that waited finds nothing to publish
            held, self._held = self._held, None
            self._publish(held)

    def _publish(self, held: deque[dict[str, str | int | bool | None]] | None) -> None:
        self._move(held, RING_CAPACITY)
        lost, self._lost = self._lost, 0
        for _ in range(lost):
            self._sink.count_dropped(SINKS)

    def _move(self, held: deque[dict[str, str | int | bool | None]] | None, limit: int) -> None:
        if held is not None:
            for _ in range(min(len(held), limit)):  # not until it is empty: a busy host could keep adding
                self._sink.offer_flat(held.popleft())
